"""Staying signed in to `baton app`: across restarts, with codes that work once, and until you sign out. And its one port."""
import os
import socket
import stat
import time
import unittest

from app_helpers import AppTest, free_port, wait_for


class SigningIn(AppTest):
    def setUp(self):
        super().setUp()
        self.fixed = free_port()

    def test_the_cookie_lasts_across_restarts_and_no_script_or_other_site_gets_it(self):
        self.open_app()
        status, headers, _ = self.ask("GET", f"/?code={self.sign_in_code()}", secret=False)
        self.assertEqual((status, headers["Location"]), (303, "/"))
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/", "Max-Age=34560000"):
            self.assertIn(flag, headers["Set-Cookie"])
        self.assertEqual(self.ask("GET", "/")[1]["Set-Cookie"], headers["Set-Cookie"])  # each visit makes it last longer
        old = self.cookie
        self.close_app()
        self.open_app()
        self.assertEqual((self.tries(old), self.cookie), (200, old))

    def test_the_key_is_yours_alone_and_never_leaves_its_file(self):
        first = self.open_app()
        key = self.home / "app" / "key"
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
        value = key.read_text().strip()
        wait_for(self.opened.exists, what="the browser")
        said = [first, self.opened.read_text(), self.cookie, *(self.ask("GET", p)[2] for p in ("/", "/api/state"))]
        for f in self.home.rglob("*"):
            if f.is_file() and f != key:
                said.append(f.read_text(errors="replace"))
                self.assertNotIn(self.cookie.split("=")[1], said[-1], f)
        for text in said:
            self.assertNotIn(value, text)

    def test_a_code_works_once_and_for_a_minute(self):
        self.open_app()
        folder = self.home / "app" / "codes"
        wait_for(self.opened.exists, what="the browser")
        for unused in folder.iterdir():  # the one the browser was given
            unused.unlink()
        code = self.sign_in_code()
        self.assertEqual(self.ask("GET", f"/?code={code}", secret=False)[0], 303)
        status, headers, page = self.ask("GET", f"/?code={code}", secret=False)
        self.assertEqual(status, 403)
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn("used already", page)
        self.assertIn("baton app", page)
        self.assertEqual(self.ask("GET", f"/?code={code}")[0], 303)  # a signed-in browser that opens it again just gets the page
        late = self.sign_in_code()
        [saved] = folder.iterdir()
        self.assertNotIn(late, saved.name)
        os.utime(saved, (time.time() - 61,) * 2)
        self.assertEqual(self.ask("GET", f"/?code={late}", secret=False)[0], 403)
        self.assertEqual(list(folder.iterdir()), [])
        used = self.sign_in_code()
        self.assertEqual(self.ask("GET", f"/?code={used}", secret=False)[0], 303)
        self.close_app()
        self.open_app()
        self.assertEqual(self.ask("GET", f"/?code={used}", secret=False)[0], 403)  # also after a restart
        for odd in ("..%2Fkey", "%00", "%ff", "x" * 5000):
            self.assertEqual(self.ask("GET", f"/?code={odd}", secret=False)[0], 403)

    def test_signing_out_counts_at_once_and_the_page_says_what_to_do(self):
        self.open_app()
        wait_for(self.opened.exists, what="the first page")  # so the last one opened below is the new one
        waiting, old = self.sign_in_code(), self.cookie
        code, out = self.baton("app", "--sign-out")
        self.assertEqual((code, self.tries(old)), (0, 403), out)
        self.assertEqual(self.ask("GET", f"/?code={waiting}", secret=False)[0], 403)
        page = self.ask("GET", "/")[2]
        self.assertIn("signed out", page)
        self.assertIn("<code>baton app</code>", page)
        self.assertIn('"signed_out": true', self.ask("GET", "/api/state")[2])
        self.assertEqual(self.baton("app", env=self.app_env())[0], 0)
        again = self.opened.read_text().split()[-1].partition(self.host)[2]
        new = self.ask("GET", again, secret=False)[1]["Set-Cookie"].split(";")[0]
        self.assertNotEqual(new, old)
        self.assertEqual((self.tries(new), self.tries(old)), (200, 403))


class OnePort(AppTest):
    def test_a_taken_port_is_said_and_no_other_is_used(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            self.fixed = s.getsockname()[1]
            code, out = self.baton("app", env=self.app_env())
        self.assertEqual(code, 1)
        self.assertIn(f"always uses port {self.fixed}", out)
        self.assertIn(f"(process {os.getpid()})", out)
        self.assertNotIn("http://", out)
        self.assertFalse(self.opened.exists())
        self.open_app()  # and once it's free, it's that one
        self.assertEqual(self.port, self.fixed)

    def test_an_older_app_that_still_runs_is_said(self):
        self.open_app()
        lock = self.home / "app" / "lock"
        lock.write_text(lock.read_text().replace('"port"', '"no"'))
        code, out = self.baton("app", env=self.app_env())
        self.assertEqual(code, 1)
        self.assertIn("older version", out)


if __name__ == "__main__":
    unittest.main()
