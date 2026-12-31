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
        self._per_step_metric_names = set()
        self._candidate_metric_names = set()
        self._epoch_metric_names = set()
        self._metric_last_seen_step = {}
        self._stream_established = False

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
        # epoch metrics, so plain names are classified by arrival pattern,
        # per metric name, not per record. Mixed records are split.
        #
        # - Names Lightning marks as epoch-level (the _epoch suffix and the
        #   usual val_/validation_/test_ prefixes) are always kept, and so
        #   are names already classified as epoch metrics.
        # - Names already classified as per-step are kept only on cadence.
        #   A repeated step does not exempt them: two split per-step calls
        #   sharing a step are thinned like any other per-step record.
        # - A plain name first seen on cadence is ambiguous, so it is kept
        #   as a candidate and its next arrival decides. Arriving on
        #   cadence again is a sampled per-step stream. Arriving off
        #   cadence, or repeating the same step, is an epoch record: for
        #   example train_acc first logged at step 49 and again at step
        #   50, or at step 99 and again at step 129, with an interval of
        #   50. Both records are kept and the name becomes an epoch
        #   metric, including at consecutive steps after that.
        # - A plain name first seen off cadence after a per-step stream
        #   is established (a per-step name has arrived on cadence or
        #   at a second step) is a new name
        #   interrupting that stream, such as train_acc first arriving
        #   at an epoch end at step 129 after periodic records at steps
        #   49 and 99, or repeating the last training step. It is kept
        #   and remembered as an epoch metric.
        # - A plain name first seen off cadence before any stream is
        #   established is treated as sampled per-step output, not as an
        #   epoch metric. The Trainer may already be sampling, so with
        #   an interval of 100, loss arriving at steps 49, 99, 149, ...
        #   is thinned to steps 99, 199, ... instead of being kept every
        #   time from its first arrival.
        #
        # The hook cannot distinguish every case, so the limits are: an
        # epoch record first arriving off cadence before any per-step
        # stream has been seen is thinned as sampled per-step output; an
        # epoch name first seen on cadence and again on cadence is
        # classified per-step, so a later off-cadence record with that
        # name is dropped; a per-step metric first appearing off cadence
        # after the stream is established is kept as an epoch metric;
        # and an epoch aggregate sharing its name with a known per-step
        # metric is thinned off cadence. Name-marked epoch metrics are
        # not affected by any of this.
        metrics = metrics or {}

        if step is None or self.log_every_n_steps == 1:
            kept = dict(metrics)
        else:
            on_cadence = (step + 1) % self.log_every_n_steps == 0
            stream_established = self._stream_established
            kept = {}
            for name, value in metrics.items():
                if _is_epoch_metric_name(name) or name in self._epoch_metric_names:
                    kept[name] = value
                elif name in self._per_step_metric_names:
                    if on_cadence:
                        kept[name] = value
                elif name in self._candidate_metric_names:
                    kept[name] = value
                    self._candidate_metric_names.discard(name)
                    if on_cadence and step != self._metric_last_seen_step.get(name):
                        self._per_step_metric_names.add(name)
                    else:
                        self._epoch_metric_names.add(name)
                elif on_cadence:
                    kept[name] = value
                    self._candidate_metric_names.add(name)
                elif stream_established:
                    kept[name] = value
                    self._epoch_metric_names.add(name)
                else:
                    self._per_step_metric_names.add(name)

        if kept:
            self.logger.log_metrics(kept, step)

        # A missing step must not overwrite the step state: a record at
        # step None between stepped records neither establishes the
        # stream nor breaks the classification of later records.
        if step is not None:
            on_cadence = (step + 1) % self.log_every_n_steps == 0
            for name in metrics:
                if _is_epoch_metric_name(name):
                    continue
                if name in self._per_step_metric_names and (
                    on_cadence or self._metric_last_seen_step.get(name) not in (None, step)
                ):
                    self._stream_established = True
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
