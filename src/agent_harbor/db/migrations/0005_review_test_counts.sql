-- Review evidence: the passed / failed / skipped counts parsed from the test command's summary
-- line (pytest), so the approval message and merge notification can show what did not run.
-- NULL when the summary could not be parsed; the exit code (test_exit_code) stays authoritative.
ALTER TABLE review_report ADD COLUMN test_passed_count INTEGER;
ALTER TABLE review_report ADD COLUMN test_failed_count INTEGER;
ALTER TABLE review_report ADD COLUMN test_skipped_count INTEGER;
