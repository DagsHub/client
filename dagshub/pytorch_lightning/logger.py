from argparse import Namespace
from typing import Iterable, Optional, Union

from pytorch_lightning.utilities.distributed import rank_zero_only
from pytorch_lightning.loggers.base import LightningLoggerBase, rank_zero_experiment

from ..logger import DAGsHubLogger as LoggerImpl


def _is_epoch_metric_name(name) -> bool:
    if not isinstance(name, str):
        return False
    lowered = name.lower()
    return lowered.endswith("_epoch") or lowered.startswith(("val_", "validation_", "test_"))


def _metric_name_set(names, parameter_name) -> set:
    if names is None:
        return set()
    if isinstance(names, str):
        names = [names]
    try:
        result = set(names)
    except TypeError:
        raise ValueError(parameter_name + " must be a metric name or an iterable of metric names")
    if not all(isinstance(name, str) and name for name in result):
        raise ValueError(parameter_name + " must contain only non-empty metric names")
    return result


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
        epoch_metric_names: Optional[Union[str, Iterable[str]]] = None,
        per_step_metric_names: Optional[Union[str, Iterable[str]]] = None,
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
        :param epoch_metric_names: Plain metric names that are epoch-level and
            must always be recorded, for example "train_acc". A single name or
            an iterable of names.
        :param per_step_metric_names: Plain metric names that are per-step and
            should be thinned to the interval cadence, for example "loss".
            A single name or an iterable of names. Lightning's log_metrics
            hook does not say which kind a plain name is, and arrival steps
            alone cannot tell an epoch-only name from a sampled per-step
            name, so undeclared plain names are preserved rather than
            guessed at and possibly dropped. Declare per-step names here
            to thin them.
        """
        if isinstance(log_every_n_steps, bool) or not isinstance(log_every_n_steps, int) or log_every_n_steps < 1:
            raise ValueError("log_every_n_steps must be a positive integer")
        epoch_metric_names = _metric_name_set(epoch_metric_names, "epoch_metric_names")
        per_step_metric_names = _metric_name_set(per_step_metric_names, "per_step_metric_names")
        overlap = epoch_metric_names & per_step_metric_names
        if overlap:
            raise ValueError(
                "metric names cannot be both epoch-level and per-step: " + ", ".join(sorted(overlap))
            )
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
        self._per_step_metric_names = per_step_metric_names
        self._epoch_metric_names = epoch_metric_names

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
        # kind a record is. Arrival steps alone cannot distinguish the
        # cases: an epoch-only train_acc at steps 49, 99 and 129 with an
        # interval of 50 looks exactly like a sampled per-step metric, and
        # a per-step accuracy first appearing at step 149 after loss at
        # steps 49 and 99 looks exactly like a new epoch metric. Guessing
        # from the pattern either drops epoch records or keeps sampled
        # per-step records, so classification is explicit instead:
        #
        # - Names Lightning marks as epoch-level (the _epoch suffix and the
        #   usual val_/validation_/test_ prefixes), and names declared in
        #   epoch_metric_names, are always kept.
        # - Names declared in per_step_metric_names are kept only on
        #   cadence. A repeated step does not exempt them: two split
        #   per-step calls sharing a step are thinned like any other
        #   per-step record.
        # - Undeclared plain names are ambiguous, so they are preserved.
        #   That is the safe side: an extra record rather than a lost
        #   epoch metric. Declare per-step names to thin them.
        #
        # Mixed records are split per metric name.
        metrics = metrics or {}

        if step is None or self.log_every_n_steps == 1:
            kept = dict(metrics)
        else:
            on_cadence = (step + 1) % self.log_every_n_steps == 0
            kept = {
                name: value
                for name, value in metrics.items()
                if on_cadence
                or _is_epoch_metric_name(name)
                or name in self._epoch_metric_names
                or name not in self._per_step_metric_names
            }

        if kept:
            self.logger.log_metrics(kept, step)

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
