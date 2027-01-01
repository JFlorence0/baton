"""Opt in with python3 -m unittest discover -s tests -p live_shortening.py.

The edits in live_reading.py may fit without dropping anything. Here the real local model has to read more than its
whole context before it edits, so older reading must be dropped on the way. A temporary copy only.
"""
import unittest

import live_reading


class PastTheContext(live_reading.BigFiles):
    rows = []
    test_1_sentence_near_the_end_of_the_readme = test_2_paragraph_under_a_heading_in_the_readme = None
    test_3_label_in_the_page = None

    def test_read_it_all_then_edit(self):
        self.replaced("Whole README.md, then a sentence", "README.md", "docs",
                      "so they cost nothing.", "so running them is free.",
                      "Read README.md from line 1 to its end, in order, with read_file and start, one part at a time. Don't use search. "
                      "Then, in its \"Tests\" section near the end, change \"so they cost nothing.\" to "
                      "\"so running them is free.\" Change nothing else. No tests are needed.")
        self.assertGreater(self.room["shortened"], 0, self.seen)


if __name__ == "__main__":
    unittest.main()
