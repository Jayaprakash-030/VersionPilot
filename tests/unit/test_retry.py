import unittest

from versionpilot.core.retry import run_with_retry
from email.message import Message
from urllib.error import HTTPError

from versionpilot.core.retry import RetryError


class TestRetry(unittest.TestCase):
    def test_run_with_retry_eventually_succeeds(self) -> None:
        state = {"attempts": 0}

        def flaky() -> str:
            state["attempts"] += 1
            if state["attempts"] < 3:
                raise TimeoutError("temporary")
            return "ok"

        result = run_with_retry(flaky, max_attempts=3, base_delay_seconds=0.001)
        self.assertEqual(result, "ok")
        self.assertEqual(state["attempts"], 3)


def _http_error(code: int) -> HTTPError:
    return HTTPError("https://example.test", code, "error", Message(), None)


class TestRetryErrorHandling(unittest.TestCase):
    def test_404_is_raised_as_is_without_retrying(self) -> None:
        calls = {"n": 0}

        def not_found() -> str:
            calls["n"] += 1
            raise _http_error(404)

        with self.assertRaises(HTTPError) as ctx:
            run_with_retry(not_found, max_attempts=3, base_delay_seconds=0.001)
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(calls["n"], 1)

    def test_server_error_is_retried_then_wrapped_with_real_count(self) -> None:
        calls = {"n": 0}

        def busy() -> str:
            calls["n"] += 1
            raise _http_error(503)

        with self.assertRaises(RetryError) as ctx:
            run_with_retry(busy, max_attempts=3, base_delay_seconds=0.001)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(ctx.exception.attempts, 3)
        self.assertIn("after 3 attempts", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, HTTPError)

    def test_non_http_error_stops_after_one_attempt(self) -> None:
        calls = {"n": 0}

        def bad_reply() -> str:
            calls["n"] += 1
            raise ValueError("not JSON")

        with self.assertRaises(RetryError) as ctx:
            run_with_retry(bad_reply, max_attempts=3, base_delay_seconds=0.001)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(ctx.exception.attempts, 1)
        self.assertIn("after 1 attempt:", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
