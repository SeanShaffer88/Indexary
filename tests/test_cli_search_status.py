"""CLI contract for search_with_status integration; stdout stays compatible."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import unittest
from unittest.mock import patch
from indexary.cli import main

class SearchStatusCLITests(unittest.TestCase):
    def test_legacy_list_and_optin_status(self):
        diag={"results":[{"id":1}],"complete":False,"candidate_rows_fetched":5,"stale_documents_detected":4}
        for args,want in [(["search","word"],diag["results"]),(["search","word","--status"],diag)]:
            stdout,stderr=StringIO(),StringIO()
            with patch("indexary.cli.Library") as cls,redirect_stdout(stdout),redirect_stderr(stderr):
                cls.return_value.__enter__.return_value.search_with_status.return_value=diag
                self.assertEqual(main(args),0)
            self.assertEqual(json.loads(stdout.getvalue()),want)
            self.assertEqual("search incomplete" in stderr.getvalue(), "--status" not in args)
        diag["complete"]=True
        stdout,stderr=StringIO(),StringIO()
        with patch("indexary.cli.Library") as cls,redirect_stdout(stdout),redirect_stderr(stderr):
            cls.return_value.__enter__.return_value.search_with_status.return_value=diag
            self.assertEqual(main(["search","word"]),0)
        self.assertEqual(stderr.getvalue(),"")
