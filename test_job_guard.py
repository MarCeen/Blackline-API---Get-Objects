import io
import unittest
from unittest.mock import Mock
from blackline_jobs import BASE, ReadGuard, reader


class GuardTests(unittest.TestCase):
    def test_allowed(self):
        log = io.StringIO()
        guard = ReadGuard(log)
        guard.check("GET", BASE + "?secret=example", browser=True)
        guard.locked = True
        context = Mock()
        context.request.get.return_value.status = 200
        fetch = reader(context, {"authorization": "example"}, guard)
        for path in ("", "/123/history", "/123/erpmetadata"):
            fetch(path)
        self.assertEqual(context.request.get.call_count, 3)
        self.assertEqual(context.request.get.call_args.kwargs["max_redirects"], 0)
        self.assertNotIn("example", log.getvalue())

    def test_block(self):
        for method in ["POST", "PUT", "DELETE", "PATCH"]:
            route = Mock()
            route.request.method = method
            route.request.url = BASE + "/123/history"
            guard = ReadGuard(io.StringIO())
            guard.route(route)
            route.abort.assert_called_once()
            route.continue_.assert_not_called()
            with self.assertRaises(PermissionError):
                guard.check("GET", BASE)

    def test_paths(self):
        for path in ["/cancel", "/12/history?x=y", "/../admin", "/statustypes", "/1/run"]:
            context = Mock()
            guard = ReadGuard(io.StringIO())
            guard.locked = True
            with self.assertRaises(PermissionError):
                reader(context, {}, guard)(path)
            context.request.get.assert_not_called()
        with self.assertRaises(PermissionError):
            ReadGuard(io.StringIO()).check("GET", "https://example.org/api/dmp/jobs")
