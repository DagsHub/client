from argparse import Namespace
from typing import Optional, Union

from pytorch_lightning.utilities.distributed import rank_zero_only
from pytorch_lightning.loggers.base import LightningLoggerBase, rank_zero_experiment

from ..logger import DAGsHubLogger as LoggerImpl


def _is_epoch_record(metrics) -> bool:
    if not metrics:
        return False
    for name in metrics:
        if not isinstance(name, str):
            continue
        lowered = name.lower()
        if lowered.endswith("_epoch") or lowered.startswith(("val_", "validation_", "test_")):
            return True
    return False


class DAGsHubLogger(LightningLoggerBase):
    def __init__(
        self,
        metrics_path: str = "metrics.csv",
        should_log_metrics: bool = True,
        hparams_path: str = "params.yml",
        should_log_hparams: bool = True,
        should_make_dirs: bool = True,
        status_hyperparam_name: str = "status",
        name="default",
        version: Optional[Union[int, str]] = None,
        *,
        log_every_n_steps: int = 1,
    ):
        """
        :param metrics_path: Where to save the single metrics CSV file.
        :param should_log_metrics: Whether to log metrics at all. Should probably always be True.
        :param hparams_path: Where to save the single hyperparameter YAML file.
        :param should_log_hparams: Whether to log hyperparameters to a file.
            Should be False if you want to work with hyperparameters in a dependency file,
            rather than specifying them using command line arguments.
        :param should_make_dirs: If true, the directory structure required by metrics_path and hparams_path
            will be created. Has no effect if the directory structure already exists.
        :param status_hyperparam_name: The 'status' passed by pytorch_lightning at the end of training
            will be saved as an additional hyperparameter, with this name.
            This can be useful for filtering and searching later on.
            Set to None if you don't want this to happen.
        :param log_every_n_steps: Only record per-step metrics on Lightning's logging
            cadence for this interval: steps where (step + 1) is a multiple of it,
            which is how Lightning itself decides when to log. Epoch-level records
            are always recorded (see log_metrics). 1 (the default) records every
            call. Keyword-only, after the existing parameters, so positional calls
            keep their old meaning.
        """
        if isinstance(log_every_n_steps, bool) or not isinstance(log_every_n_steps, int) or log_every_n_steps < 1:
            raise ValueError("log_every_n_steps must be a positive integer")
        super(DAGsHubLogger, self).__init__()
        self.status_hyperparam_name = status_hyperparam_name
        self.log_every_n_steps = log_every_n_steps
        # The interval is applied here, not in the core logger: Lightning
        # forwards global_step after checking (global_step + 1) against the
        # Trainer interval, so with an interval of 50 the periodic records
        # arrive at steps 49, 99, ... and the core filter (step % N == 0)
        # would drop every one of them.
        self.logger = LoggerImpl(
            metrics_path=metrics_path,
            should_log_metrics=should_log_metrics,
            hparams_path=hparams_path,
            should_log_hparams=should_log_hparams,
            should_make_dirs=should_make_dirs,
            eager_logging=False,
        )
        self._name = name or ""
        self._version = version
        self._last_step = None

    @property
    @rank_zero_experiment
    def experiment(self) -> LoggerImpl:
        r"""
        Actual ExperimentWriter object. To use ExperimentWriter features in your
        :class:`~pytorch_lightning.core.lightning.LightningModule` do the following.
        Example::
            self.logger.experiment.some_experiment_writer_function()
        """
        return self.logger

    @rank_zero_only
    def log_metrics(self, metrics: dict, step: int):
        # Match Lightning's cadence, (step + 1) % interval == 0, and store
        # the step unchanged. A missing step is not a step metric to thin.
        #
        # Lightning sends validation-end and epoch-end records through this
        # same hook with a concrete step, and the hook does not say which
        # kind a record is. Thinning those would drop most validation and
        # epoch metrics, so epoch-level records are always kept. They are
        # recognized by name (Lightning's own on_epoch suffix _epoch and
        # the usual val_/validation_/test_ prefixes) and by step: an
        # epoch-end record repeats the last training step instead of
        # advancing it, so a record at the same step as the previous call
        # is not a new step to thin. Only plain per-step records at a new
        # step go through the interval filter. An epoch record with a
        # plain name at a step never seen before cannot be told apart
        # from a per-step record and may still be thinned.
        same_step = step is not None and step == self._last_step
        self._last_step = step
        if (
            step is None
            or same_step
            or (step + 1) % self.log_every_n_steps == 0
            or _is_epoch_record(metrics)
        ):
            self.logger.log_metrics(metrics, step)

    @rank_zero_only
    def log_hyperparams(self, params: Namespace):
        self.logger.log_hyperparams(params.__dict__)

    @rank_zero_only
    def save(self):
        self.logger.save()

    @rank_zero_only
    def close(self):
        self.logger.close()

    @rank_zero_only
    def finalize(self, status: str):
        if self.status_hyperparam_name is not None and self.status_hyperparam_name not in self.logger.hparams:
            self.logger.log_hyperparams({self.status_hyperparam_name: status})
        self.logger.save_hparams()

    @property
    def name(self) -> str:
        return self._name

    @property
    def version(self) -> str:
        return self._version
