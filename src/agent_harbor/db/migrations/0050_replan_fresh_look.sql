-- task 0126: one owner-granted fresh diagnosis per failure record. Additive: one nullable column.
-- NULL = never granted; 'granted' = the owner released the record (`dev abandon`) or ran
-- `failures replan <task> --fresh`, so the next diagnosis may run although one already ran;
-- 'used' = that fresh diagnosis was queued. It never goes back to NULL or 'granted', so the
-- fresh look happens at most once per record.
ALTER TABLE run_failure ADD COLUMN fresh_look TEXT CHECK (fresh_look IN ('granted', 'used'));
