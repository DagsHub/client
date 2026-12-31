import tempfile
import os.path
import re
import yaml
from dagshub.logger import dagshub_logger, DAGsHubLogger


def in_tmp_dir(f):
    with tempfile.TemporaryDirectory() as d:
        metrics_path = os.path.join(d, "metrics.csv")
        hparams_path = os.path.join(d, "hparams.yml")
        f(metrics_path, hparams_path)


def test_context_manager_no_eager_logging():
    def f(metrics_path, hparams_path):
        with dagshub_logger(metrics_path=metrics_path, hparams_path=hparams_path, eager_logging=False) as logger:
            logger.log_metrics({"a": 1, "b": 2})
            logger.log_hyperparams({"R": 2, "D": 2})
            logger.log_metrics(a=3, c=42, step_num=2)
            logger.log_hyperparams(R=5, lr=1e-4)
            assert not os.path.exists(metrics_path)
            assert not os.path.exists(hparams_path)

        assert os.path.exists(metrics_path)
        assert os.path.exists(hparams_path)

        with open(metrics_path) as metrics_file:
            assert metrics_file.readline() == "Name,Value,Timestamp,Step\n"
            assert re.compile('^"a",1,\\d+,1\n$').match(metrics_file.readline())
            assert re.compile('^"b",2,\\d+,1\n$').match(metrics_file.readline())
            assert re.compile('^"a",3,\\d+,2\n$').match(metrics_file.readline())
            assert re.compile('^"c",42,\\d+,2\n$').match(metrics_file.readline())
            assert not metrics_file.readline()

        with open(hparams_path) as hparams_file:
            assert yaml.safe_load(hparams_file) == {"R": 5, "D": 2, "lr": 1e-4}

    in_tmp_dir(f)


def test_eager_logging():
    def f(metrics_path, hparams_path):
        logger = DAGsHubLogger(metrics_path=metrics_path, hparams_path=hparams_path, eager_logging=True)
        assert os.path.exists(metrics_path)
        assert os.path.exists(hparams_path)
        logger.close()

    in_tmp_dir(f)


def test_forbidden_csv_chars_in_metric_names():
    def f(metrics_path, hparams_path):
        with dagshub_logger(metrics_path=metrics_path, hparams_path=hparams_path) as logger:
            logger.log_metrics(
                {
                    "this/is/forbidden": 1,
                    "so,is,this": 2,
                    'and "this"': 3,
                    "also \n this": 4,
                    "normal": 5,
                }
            )

        lines = list(open(metrics_path))
        assert lines[0] == "Name,Value,Timestamp,Step\n"
        assert lines[1].startswith('"this/is/forbidden",1'), lines[1]
        assert lines[2].startswith('"so,is,this",2'), lines[2]
        assert lines[3].startswith('"and ""this""",3'), lines[3]
        assert lines[4] == '"also \n'
        assert lines[5].startswith(' this",4'), lines[5]
        assert lines[6].startswith('"normal",5'), lines[6]

    in_tmp_dir(f)


if __name__ == "__main__":
    test_forbidden_csv_chars_in_metric_names()
    test_context_manager_no_eager_logging()
    test_eager_logging()


def test_log_every_n_steps():
    def f(metrics_path, hparams_path):
        with dagshub_logger(metrics_path=metrics_path, hparams_path=hparams_path, log_every_n_steps=3) as logger:
            for step in range(1, 10):
                logger.log_metrics({"loss": step}, step_num=step)

        lines = list(open(metrics_path))
        assert lines[0] == "Name,Value,Timestamp,Step\n"
        steps = [int(line.rsplit(",", 1)[1]) for line in lines[1:]]
        assert steps == [3, 6, 9]

    in_tmp_dir(f)


def test_log_every_n_steps_keeps_default_and_epoch_records():
    def f(metrics_path, hparams_path):
        with dagshub_logger(metrics_path=metrics_path, hparams_path=hparams_path, log_every_n_steps=3) as logger:
            # No step number: not a step metric, always recorded (at step 1).
            logger.log_metrics({"unstepped": 1})
            logger.log_metrics({"none_step": 1}, step_num=None)
            # Explicit step that is not a multiple of 3: dropped.
            logger.log_metrics({"stepped": 1}, step_num=1)
            # Epoch-level record at a non-multiple step: always recorded.
            logger.log_epoch_metrics({"val_loss": 0.5}, step_num=4)
            logger.log_metrics({"loss": 0.25}, step_num=6)
            # A metric named "force" passed as a keyword stays a metric.
            logger.log_metrics(force=0.7)

        lines = list(open(metrics_path))
        assert lines[0] == "Name,Value,Timestamp,Step\n"
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [("unstepped", 1), ("none_step", 1), ("val_loss", 4), ("loss", 6), ("force", 1)]

    in_tmp_dir(f)


def test_log_every_n_steps_rejects_invalid_values():
    import pytest

    for bad_value in (0, -1, -10, True, False, None, "3", 2.5):
        with pytest.raises(ValueError):
            DAGsHubLogger(log_every_n_steps=bad_value)


def _lightning_logger_class():
    # pytorch_lightning is not a dev dependency, so stub the three names the
    # adapter imports when it is absent. The adapter logic under test does
    # not need the real framework.
    import importlib.util
    import sys
    import types

    try:
        has_pytorch_lightning = importlib.util.find_spec("pytorch_lightning") is not None
    except (ImportError, ValueError):
        # A stub inserted by an earlier call in this process has no spec.
        has_pytorch_lightning = "pytorch_lightning" in sys.modules
    if not has_pytorch_lightning:
        def identity_decorator(func):
            return func

        distributed = types.ModuleType("pytorch_lightning.utilities.distributed")
        distributed.rank_zero_only = identity_decorator
        base = types.ModuleType("pytorch_lightning.loggers.base")
        base.LightningLoggerBase = object
        base.rank_zero_experiment = identity_decorator
        for name, module in [
            ("pytorch_lightning", types.ModuleType("pytorch_lightning")),
            ("pytorch_lightning.utilities", types.ModuleType("pytorch_lightning.utilities")),
            ("pytorch_lightning.utilities.distributed", distributed),
            ("pytorch_lightning.loggers", types.ModuleType("pytorch_lightning.loggers")),
            ("pytorch_lightning.loggers.base", base),
        ]:
            sys.modules.setdefault(name, module)

    from dagshub.pytorch_lightning.logger import DAGsHubLogger as LightningLogger

    return LightningLogger


def test_pytorch_lightning_log_every_n_steps_matches_lightning_cadence():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        # Positional arguments keep their old meaning; the interval is
        # keyword-only after them.
        logger = LightningLogger(metrics_path, True, hparams_path, True, True, "status", log_every_n_steps=50, per_step_metric_names=["loss"], epoch_metric_names=["train_acc"])
        assert logger.status_hyperparam_name == "status"
        # Lightning forwards global_step after checking (global_step + 1)
        # against the Trainer interval, so an interval of 50 arrives as
        # steps 49, 99, ... Those must be kept, with the step unchanged,
        # and the steps in between dropped.
        for step in (0, 48, 49, 50, 98, 99, 100):
            logger.log_metrics({"loss": step}, step)
        # Validation-end and epoch-end records arrive through the same hook
        # with a concrete step. They must be kept even when the step is not
        # on the interval cadence, or most epoch metrics would be lost.
        logger.log_metrics({"val_loss": 0.5}, 129)
        logger.log_metrics({"train_loss_epoch": 0.25}, 130)
        logger.log_metrics({"loss": 131}, 131)
        # A plain-named epoch record repeats the last training step.
        # It is declared in epoch_metric_names, so it is kept.
        logger.log_metrics({"train_acc": 0.9}, 131)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [
            ("loss", 49),
            ("loss", 99),
            ("val_loss", 129),
            ("train_loss_epoch", 130),
            ("train_acc", 131),
        ]

    in_tmp_dir(f)


def test_pytorch_lightning_plain_epoch_record_at_unseen_step():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        logger = LightningLogger(
            metrics_path, True, hparams_path, True, True, "status",
            log_every_n_steps=50, per_step_metric_names="loss", epoch_metric_names="train_acc",
        )
        # Periodic per-step records on Lightning's cadence.
        logger.log_metrics({"loss": 49}, 49)
        logger.log_metrics({"loss": 99}, 99)
        # Plain-named epoch record at a step with no preceding call at
        # that step. This is the case same-step handling alone dropped.
        logger.log_metrics({"train_acc": 0.9}, 129)
        # Training resumes at the next steps; the known per-step metric
        # is thinned off cadence again.
        logger.log_metrics({"loss": 130}, 130)
        logger.log_metrics({"loss": 131}, 131)
        logger.log_metrics({"loss": 149}, 149)
        # The same plain epoch metric at the next epoch end, again with
        # no preceding call at that step, is kept as well.
        logger.log_metrics({"train_acc": 0.95}, 179)
        logger.log_metrics({"loss": 180}, 180)
        logger.log_metrics({"loss": 199}, 199)
        # A mixed record keeps the epoch metric and drops the per-step
        # metric in the same call.
        logger.log_metrics({"loss": 229, "train_acc": 0.97}, 229)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [
            ("loss", 49),
            ("loss", 99),
            ("train_acc", 129),
            ("loss", 149),
            ("train_acc", 179),
            ("loss", 199),
            ("train_acc", 229),
        ]

    in_tmp_dir(f)


def test_pytorch_lightning_consecutive_epoch_records_are_kept():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        logger = LightningLogger(
            metrics_path, True, hparams_path, True, True, "status",
            log_every_n_steps=50, per_step_metric_names="loss", epoch_metric_names="train_acc",
        )
        logger.log_metrics({"loss": 49}, 49)
        logger.log_metrics({"loss": 99}, 99)
        # Plain-named epoch records at consecutive steps, two short
        # epochs in a row, declared as epoch-level so both are kept.
        logger.log_metrics({"train_acc": 0.9}, 129)
        logger.log_metrics({"train_acc": 0.91}, 130)
        # The known per-step metric is still thinned off cadence.
        logger.log_metrics({"loss": 131}, 131)
        logger.log_metrics({"loss": 149}, 149)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [
            ("loss", 49),
            ("loss", 99),
            ("train_acc", 129),
            ("train_acc", 130),
            ("loss", 149),
        ]

    in_tmp_dir(f)


def test_pytorch_lightning_epoch_record_first_seen_on_cadence():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        logger = LightningLogger(metrics_path, True, hparams_path, True, True, "status", log_every_n_steps=50, epoch_metric_names="train_acc")
        # A plain epoch-only metric first logged on cadence, declared
        # as epoch-level: the next epoch record off cadence is kept too.
        logger.log_metrics({"train_acc": 0.9}, 49)
        logger.log_metrics({"train_acc": 0.91}, 50)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [("train_acc", 49), ("train_acc", 50)]

    in_tmp_dir(f)


def test_pytorch_lightning_epoch_record_first_seen_on_cadence_then_gap():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        logger = LightningLogger(metrics_path, True, hparams_path, True, True, "status", log_every_n_steps=50, epoch_metric_names="train_acc")
        # Same case with a gap: first declared epoch record on cadence
        # at step 99, next at step 129 off cadence. Both are kept.
        logger.log_metrics({"train_acc": 0.9}, 99)
        logger.log_metrics({"train_acc": 0.91}, 129)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [("train_acc", 99), ("train_acc", 129)]

    in_tmp_dir(f)


def test_pytorch_lightning_sampled_per_step_records_are_thinned():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        logger = LightningLogger(metrics_path, True, hparams_path, True, True, "status", log_every_n_steps=100, per_step_metric_names="loss")
        # The Trainer already samples per-step records every 50 steps.
        # With an interval of 100 they are thinned to the cadence
        # steps, not kept every time from the first arrival at step 49.
        for step in (49, 99, 149, 199, 249, 299):
            logger.log_metrics({"loss": step}, step)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [("loss", 99), ("loss", 199), ("loss", 299)]

    in_tmp_dir(f)


def test_pytorch_lightning_repeated_step_per_step_calls_are_thinned():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        logger = LightningLogger(
            metrics_path, True, hparams_path, True, True, "status",
            log_every_n_steps=50, per_step_metric_names=["lr", "loss"],
        )
        # Two split per-step calls sharing a step do not exempt the
        # second call from filtering.
        for step in (0, 1, 2, 3):
            logger.log_metrics({"lr": 0.01}, step)
            logger.log_metrics({"loss": step}, step)
        # On cadence both are kept, as per-step records.
        logger.log_metrics({"lr": 0.01}, 49)
        logger.log_metrics({"loss": 49}, 49)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [("lr", 49), ("loss", 49)]

    in_tmp_dir(f)


def test_pytorch_lightning_missing_step_does_not_break_classification():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        logger = LightningLogger(
            metrics_path, True, hparams_path, True, True, "status",
            log_every_n_steps=50, per_step_metric_names="loss", epoch_metric_names="train_acc",
        )
        logger.log_metrics({"loss": 49}, 49)
        logger.log_metrics({"loss": 99}, 99)
        logger.log_metrics({"train_acc": 0.9}, 129)
        # A missing-step record between stepped records is kept and
        # does not break the next stepped record.
        logger.log_metrics({"train_acc": 0.91}, None)
        logger.log_metrics({"train_acc": 0.92}, 131)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [
            ("loss", 49),
            ("loss", 99),
            ("train_acc", 129),
            ("train_acc", 1),
            ("train_acc", 131),
        ]

    in_tmp_dir(f)


def test_pytorch_lightning_undeclared_plain_names_are_thinned_by_default():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        # The interval works on its own, with no metric names declared:
        # a sampled plain per-step metric is thinned to cadence.
        logger = LightningLogger(metrics_path, True, hparams_path, True, True, "status", log_every_n_steps=100)
        for step in (49, 99, 149, 199, 249, 299):
            logger.log_metrics({"loss": step}, step)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [("loss", 99), ("loss", 199), ("loss", 299)]

    in_tmp_dir(f)

    def g(metrics_path, hparams_path):
        # The same arrival pattern for a plain epoch-only name is kept
        # when the name is declared in epoch_metric_names. Undeclared,
        # it would be thinned like a per-step metric, because the hook
        # does not identify it as epoch-level.
        logger = LightningLogger(
            metrics_path, True, hparams_path, True, True, "status",
            log_every_n_steps=50, epoch_metric_names="train_acc",
        )
        for step in (49, 99, 129):
            logger.log_metrics({"train_acc": step}, step)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [("train_acc", 49), ("train_acc", 99), ("train_acc", 129)]

    in_tmp_dir(g)


def test_pytorch_lightning_declared_per_step_metric_introduced_late_is_thinned():
    LightningLogger = _lightning_logger_class()

    def f(metrics_path, hparams_path):
        logger = LightningLogger(
            metrics_path, True, hparams_path, True, True, "status",
            log_every_n_steps=100, per_step_metric_names=["loss", "accuracy"],
        )
        # A sampled per-step metric first appearing after another
        # per-step stream is established is thinned when declared,
        # instead of being kept as a guessed epoch metric.
        logger.log_metrics({"loss": 49}, 49)
        logger.log_metrics({"loss": 99}, 99)
        for step in (149, 199, 249, 299):
            logger.log_metrics({"accuracy": step}, step)
        # Split calls at a repeated step do not exempt a declared
        # per-step metric either.
        logger.log_metrics({"loss": 300}, 300)
        logger.log_metrics({"accuracy": 300}, 300)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        recorded = [(line.split(",")[0].strip('"'), int(line.rsplit(",", 1)[1])) for line in lines[1:]]
        assert recorded == [("loss", 99), ("accuracy", 199), ("accuracy", 299)]

    in_tmp_dir(f)


def test_pytorch_lightning_metric_name_classification_validation():
    LightningLogger = _lightning_logger_class()
    import pytest

    with pytest.raises(ValueError):
        LightningLogger(epoch_metric_names="train_acc", per_step_metric_names=["train_acc"])
    with pytest.raises(ValueError):
        LightningLogger(per_step_metric_names=["loss", ""])
    with pytest.raises(ValueError):
        LightningLogger(epoch_metric_names=123)
