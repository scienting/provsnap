-- A synthetic query for the provsnap golden fixtures; the comment holds one non-ASCII character: µ
SELECT a.activity_id, a.standard_relation, a.standard_value, d.year
FROM activities a JOIN docs d USING (doc_id)
WHERE a.tid = 9
ORDER BY a.activity_id
