-- Review follow-ups (task 0011; reviews of Phases 4 and 5).
--
-- P4-MEDIUM: project_document and project.context_revision are written only by the coordinator,
-- from the authoritative bare repo's main (harbor-merge project-docs). Rows a worker reported
-- are not authoritative: drop them, their search entries and the revision they set; the
-- coordinator re-reads every project on its first pipeline round.
DELETE FROM search_doc WHERE (kind = 'decision' AND doc_key LIKE 'decision:%')
    OR (kind = 'context' AND doc_key LIKE 'context:%');
DELETE FROM project_document WHERE reported_by <> 'coordinator';
DELETE FROM search_watermark WHERE source = 'project_document';
UPDATE project SET context_revision = NULL;

-- P5-LOW: execution.route is the coordinator's routing decision (task.route); what the worker
-- claimed it ran is kept separately, as diagnostics only (/usage never reads it).
ALTER TABLE execution ADD COLUMN reported_route TEXT;
UPDATE execution SET reported_route = route,
    route = (SELECT t.route FROM task t WHERE t.task_id = execution.task_id);
