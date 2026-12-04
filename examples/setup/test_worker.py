import pytest
import worker

QUEUE = "https://sqs.ap-southeast-1.amazonaws.com/123456789012/jobs"


@pytest.mark.mockkit(
    "mocks/one_job.json",
    env={"JOBS_QUEUE": QUEUE, "IN_BUCKET": "in", "OUT_BUCKET": "out", "JOBS_TABLE": "jobs"},
)
def test_one_job():
    assert worker.run_once() == 1
