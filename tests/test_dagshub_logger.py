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


def test_pytorch_lightning_log_every_n_steps_matches_lightning_cadence():
    import pytest

    pytest.importorskip("pytorch_lightning")
    from dagshub.pytorch_lightning.logger import DAGsHubLogger as LightningLogger

    def f(metrics_path, hparams_path):
        # Positional arguments keep their old meaning; the interval is
        # keyword-only after them.
        logger = LightningLogger(metrics_path, True, hparams_path, True, True, "status", log_every_n_steps=50)
        assert logger.status_hyperparam_name == "status"
        # Lightning forwards global_step after checking (global_step + 1)
        # against the Trainer interval, so an interval of 50 arrives as
        # steps 49, 99, ... Those must be kept, with the step unchanged,
        # and the steps in between dropped.
        for step in (0, 48, 49, 50, 98, 99, 100):
            logger.log_metrics({"loss": step}, step)
        logger.save()
        logger.close()

        lines = list(open(metrics_path))
        steps = [int(line.rsplit(",", 1)[1]) for line in lines[1:]]
        assert steps == [49, 99]

    in_tmp_dir(f)
