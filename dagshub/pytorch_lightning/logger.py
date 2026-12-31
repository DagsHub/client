from argparse import Namespace
from typing import Optional, Union

from pytorch_lightning.utilities.distributed import rank_zero_only
from pytorch_lightning.loggers.base import LightningLoggerBase, rank_zero_experiment

from ..logger import DAGsHubLogger as LoggerImpl


def _is_epoch_metric_name(name) -> bool:
    if not isinstance(name, str):
        return False
    lowered = name.lower()
    return lowered.endswith("_epoch") or lowered.startswith(("val_", "validation_", "test_"))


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
        self._previous_metric_names = set()
        self._metric_last_seen_step = {}
        self._epoch_metric_names = set()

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
        # epoch metrics, so the filter is per metric name, not per record:
        #
        # - Names Lightning marks as epoch-level (the _epoch suffix and the
        #   usual val_/validation_/test_ prefixes) are always kept.
        # - A record at the same step as the previous call is an epoch-end
        #   record repeating the last training step, so it is kept whole.
        # - A plain name that has not been seen before, such as train_acc
        #   first arriving at an epoch end at step 129 after periodic
        #   records at steps 49 and 99, is kept and remembered as an
        #   epoch metric. The same applies to a known plain name that
        #   reappears after a gap in the call stream instead of in the
        #   previous call. Later records with that name are kept too,
        #   unless the name starts arriving in consecutive-step calls,
        #   which shows it is a per-step metric after all; then it stops
        #   being treated as an epoch metric and is thinned again.
        # - A known plain name in the previous call, or returning at the
        #   very next step after an epoch record, is part of the per-step
        #   stream and is thinned off cadence. Mixed records are split,
        #   so an epoch metric in the same call as a per-step metric is
        #   kept while the per-step metric is dropped.
        #
        # The hook still cannot tell apart an epoch aggregate that shares
        # its name with a per-step metric and arrives as the next
        # consecutive step; that one may be thinned. A sparse per-step
        # metric reappearing after a gap is kept, which is the safe side:
        # an extra record rather than a lost epoch metric.
        metrics = metrics or {}
        previous_step = self._last_step
        previous_names = self._previous_metric_names
        same_step = step is not None and step == previous_step
        on_cadence = step is not None and (step + 1) % self.log_every_n_steps == 0

        if step is None or same_step or on_cadence or self.log_every_n_steps == 1:
            kept = dict(metrics)
        else:
            call_gap = previous_step is None or step - previous_step > 1
            kept = {}
            for name, value in metrics.items():
                if _is_epoch_metric_name(name):
                    kept[name] = value
                elif name in self._epoch_metric_names:
                    if name in previous_names and step == previous_step + 1:
                        # Arriving in consecutive-step calls means this is
                        # a per-step metric, not an epoch metric.
                        self._epoch_metric_names.discard(name)
                    else:
                        kept[name] = value
                elif name not in self._metric_last_seen_step and step > 0:
                    # First sighting after training has started: an
                    # epoch-only metric surfacing at an epoch end.
                    self._epoch_metric_names.add(name)
                    kept[name] = value
                elif (
                    call_gap
                    and name not in previous_names
                    and step - self._metric_last_seen_step.get(name, step) > 1
                ):
                    # Reappearing after a gap in the call stream, not as
                    # part of the consecutive per-step stream.
                    self._epoch_metric_names.add(name)
                    kept[name] = value

        if kept:
            self.logger.log_metrics(kept, step)

        self._last_step = step
        self._previous_metric_names = set(metrics)
        if step is not None:
            for name in metrics:
                self._metric_last_seen_step[name] = step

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
