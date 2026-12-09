\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path=collection,pg_catalog;
CREATE INDEX IF NOT EXISTS agent_query ON agent_searches(subject,query);
CREATE INDEX IF NOT EXISTS web_ready ON work_items(plan_id,(target->>'type'),position)
    WHERE state IN ('queued','working') AND target->>'type' IN ('selected_article','web_refine','horse_web');

-- Keep the existing plan IDs, observations, work positions and article associations.
-- Apply at a worker boundary. Stop flags and completed daily plans keep their state.
CREATE TEMP TABLE web_plans ON COMMIT DROP AS
    SELECT id,kind FROM plans WHERE scope='operation' AND kind IN ('history','daily')
        AND state NOT IN ('done','failed','partial')
        AND (kind='daily' OR (input->>'source' IN ('net','yahoo')
             AND input->>'horse_search' IS DISTINCT FROM 'net')) FOR UPDATE;

WITH missing AS (
    SELECT w.plan_id,w.position,w.target FROM work_items w JOIN web_plans p ON p.id=w.plan_id
    WHERE w.target->>'type'='horse' AND w.target->>'source'='net' AND NOT (w.target ? 'decision')
        AND w.state IN ('done','partial','failed') AND NOT EXISTS (
            SELECT FROM work_items x WHERE x.plan_id=w.plan_id AND x.target ? 'queue_key'
                AND x.target->>'queue_key'='web-catchup/'||w.position::text)
), tails AS (
    SELECT w.plan_id,max(w.position) AS tail FROM work_items w JOIN web_plans p ON p.id=w.plan_id GROUP BY w.plan_id
)
INSERT INTO work_items(plan_id,position,target)
    SELECT m.plan_id,t.tail+row_number() OVER(PARTITION BY m.plan_id ORDER BY m.position),
        m.target || jsonb_build_object('type','horse_web','source','yahoo','previous_position',m.position,
                                       'queue_key','web-catchup/'||m.position::text)
    FROM missing m JOIN tails t USING(plan_id);

UPDATE work_items w SET target=jsonb_set(w.target,'{source}','"yahoo"')
    FROM web_plans p WHERE w.plan_id=p.id AND w.state IN ('queued','working')
        AND w.target->>'type'='horse' AND w.target->>'source'='net' AND NOT (w.target ? 'decision');
UPDATE plans p SET input=p.input || '{"horse_search":"yahoo"}' ||
    CASE WHEN q.kind='history' THEN '{"source":"yahoo"}'::jsonb ELSE '{}'::jsonb END
    FROM web_plans q WHERE p.id=q.id AND p.input->>'horse_search' IS DISTINCT FROM 'yahoo';

-- The refused search listing is a separate route from previously discovered article URLs.
INSERT INTO route_waits(source,retry_at,reason)
    SELECT 'net-news-search',max(w.updated_at)+interval '1 day','ニュース検索のHTTP 403'
    FROM work_items w JOIN web_plans p ON p.id=w.plan_id
    WHERE w.target->>'source'='net' AND w.target->>'type' IN ('horse','page')
        AND w.result->>'route_status'='http_403' AND w.updated_at>now()-interval '1 day'
    HAVING count(*)>0
    ON CONFLICT(source) DO UPDATE SET retry_at=excluded.retry_at,reason=excluded.reason
        WHERE route_waits.retry_at<excluded.retry_at;
COMMIT;
