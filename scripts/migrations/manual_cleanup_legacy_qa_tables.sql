-- !!! 仅限 DBA 在完成离线备份、确认无外部消费者后手工分步执行 !!!
-- !!! 严禁由应用启动、自动迁移、部署钩子或业务代码执行本文件 !!!
-- 先在只读会话执行 SELECT 并审阅结果；删除前须按变更流程审批。

-- 第一部分：清理已下线页面的权限引用，再按层级从子到父清理页面行。
-- 预览需移除的旧页面及权限数（含 /common-services 父节点及其子路由）。
SELECT p.id AS page_id, p.path, p.level, p.parent_id, COUNT(sp.id) AS permission_count
FROM system_pages AS p
LEFT JOIN system_permissions AS sp ON sp.page_id = p.id
WHERE p.path = '/agent'
   OR p.path = '/deepagents' OR p.path LIKE '/deepagents/%'
   OR p.path = '/metadata' OR p.path LIKE '/metadata/%'
   OR p.path = '/common-services' OR p.path LIKE '/common-services/%'
GROUP BY p.id, p.path, p.level, p.parent_id
ORDER BY p.level DESC, p.path;

-- 预览页面权限引用行（system_permissions.page_id 有外键，必须先处理）。
SELECT sp.*
FROM system_permissions AS sp
JOIN system_pages AS p ON p.id = sp.page_id
WHERE p.path = '/agent'
   OR p.path = '/deepagents' OR p.path LIKE '/deepagents/%'
   OR p.path = '/metadata' OR p.path LIKE '/metadata/%'
   OR p.path = '/common-services' OR p.path LIKE '/common-services/%';

-- DBA 审核并批准后，取消下方注释，分步执行并核对受影响行数。
-- START TRANSACTION;
-- DELETE sp FROM system_permissions AS sp
-- JOIN system_pages AS p ON p.id = sp.page_id
-- WHERE p.path = '/agent'
--    OR p.path = '/deepagents' OR p.path LIKE '/deepagents/%'
--    OR p.path = '/metadata' OR p.path LIKE '/metadata/%'
--    OR p.path = '/common-services' OR p.path LIKE '/common-services/%';
-- SELECT ROW_COUNT() AS deleted_permission_rows;
-- COMMIT;

-- 删除页面行前再次预览，确认旧路由均已不再被权限引用。
SELECT p.id, p.path, p.level, p.parent_id
FROM system_pages AS p
LEFT JOIN system_permissions AS sp ON sp.page_id = p.id
WHERE (p.path = '/agent'
   OR p.path = '/deepagents' OR p.path LIKE '/deepagents/%'
   OR p.path = '/metadata' OR p.path LIKE '/metadata/%'
   OR p.path = '/common-services' OR p.path LIKE '/common-services/%')
  AND sp.id IS NULL
ORDER BY p.level DESC, p.path;

-- DBA 确认预览后才可单独执行；不要与上面的权限删除合并成自动任务。
-- 注意：system_pages.parent_id 存在自引用外键，按层级从最深子节点到根节点逐层删除（level >= 2 -> level = 1 -> level = 0），避免无 ON DELETE CASCADE 时触发外键冲突。
-- START TRANSACTION;
-- DELETE FROM system_pages
-- WHERE (path = '/agent'
--    OR path = '/deepagents' OR path LIKE '/deepagents/%'
--    OR path = '/metadata' OR path LIKE '/metadata/%'
--    OR path = '/common-services' OR path LIKE '/common-services/%')
--   AND level >= 2;
-- SELECT ROW_COUNT() AS deleted_level2_plus_page_rows;
--
-- DELETE FROM system_pages
-- WHERE (path = '/agent'
--    OR path = '/deepagents' OR path LIKE '/deepagents/%'
--    OR path = '/metadata' OR path LIKE '/metadata/%'
--    OR path = '/common-services' OR path LIKE '/common-services/%')
--   AND level = 1;
-- SELECT ROW_COUNT() AS deleted_level1_page_rows;
--
-- DELETE FROM system_pages
-- WHERE (path = '/agent'
--    OR path = '/deepagents' OR path LIKE '/deepagents/%'
--    OR path = '/metadata' OR path LIKE '/metadata/%'
--    OR path = '/common-services' OR path LIKE '/common-services/%')
--   AND level = 0;
-- SELECT ROW_COUNT() AS deleted_level0_page_rows;
-- COMMIT;

-- 第二部分：16 张旧业务物理表只读盘点。
-- 某张表不存在时，其 SELECT 会报错；请 DBA 按实际 schema 逐张核查。
SELECT 'agent_chat_sessions' AS table_name, COUNT(*) AS row_count FROM agent_chat_sessions;
SELECT 'checkpoints' AS table_name, COUNT(*) AS row_count FROM checkpoints;
SELECT 'checkpoint_blobs' AS table_name, COUNT(*) AS row_count FROM checkpoint_blobs;
SELECT 'checkpoint_writes' AS table_name, COUNT(*) AS row_count FROM checkpoint_writes;
SELECT 'checkpoint_migrations' AS table_name, COUNT(*) AS row_count FROM checkpoint_migrations;
SELECT 'deepagents_analysis_sessions' AS table_name, COUNT(*) AS row_count FROM deepagents_analysis_sessions;
SELECT 'deepagents_analysis_scores' AS table_name, COUNT(*) AS row_count FROM deepagents_analysis_scores;
SELECT 'metadata_knowledge_documents' AS table_name, COUNT(*) AS row_count FROM metadata_knowledge_documents;
SELECT 'metadata_knowledge_fragments' AS table_name, COUNT(*) AS row_count FROM metadata_knowledge_fragments;
SELECT 'system_training_records' AS table_name, COUNT(*) AS row_count FROM system_training_records;
SELECT 'system_prompt_templates' AS table_name, COUNT(*) AS row_count FROM system_prompt_templates;
SELECT 'metadata_tables' AS table_name, COUNT(*) AS row_count FROM metadata_tables;
SELECT 'metadata_columns' AS table_name, COUNT(*) AS row_count FROM metadata_columns;
SELECT 'metadata_glossary_terms' AS table_name, COUNT(*) AS row_count FROM metadata_glossary_terms;
SELECT 'metadata_relation_field_config' AS table_name, COUNT(*) AS row_count FROM metadata_relation_field_config;
SELECT 'metadata_fine_reports' AS table_name, COUNT(*) AS row_count FROM metadata_fine_reports;

-- MySQL table metadata preview (filter to existing legacy tables).
SHOW TABLE STATUS WHERE Name IN (
  'agent_chat_sessions', 'checkpoints', 'checkpoint_blobs', 'checkpoint_writes',
  'checkpoint_migrations', 'deepagents_analysis_sessions', 'deepagents_analysis_scores',
  'metadata_knowledge_documents', 'metadata_knowledge_fragments', 'system_training_records',
  'system_prompt_templates', 'metadata_tables', 'metadata_columns',
  'metadata_glossary_terms', 'metadata_relation_field_config', 'metadata_fine_reports'
);

-- 经离线备份、外部消费者核实、数据负责人审批后，DBA 可按严格“先子表后父表”顺序逐表取消对应注释。
-- 1. DeepAgents（子表 deepagents_analysis_scores -> 父表 deepagents_analysis_sessions）
-- DROP TABLE `deepagents_analysis_scores`;
-- DROP TABLE `deepagents_analysis_sessions`;
-- 2. 知识库文档（子表 metadata_knowledge_fragments -> 父表 metadata_knowledge_documents）
-- DROP TABLE `metadata_knowledge_fragments`;
-- DROP TABLE `metadata_knowledge_documents`;
-- 3. 元数据表/字段/关系（子表 metadata_columns -> metadata_tables & metadata_relation_field_config）
-- DROP TABLE `metadata_columns`;
-- DROP TABLE `metadata_tables`;
-- DROP TABLE `metadata_relation_field_config`;
-- 4. Agent 对话与 LangGraph Checkpoints
-- DROP TABLE `checkpoint_writes`;
-- DROP TABLE `checkpoint_blobs`;
-- DROP TABLE `checkpoints`;
-- DROP TABLE `checkpoint_migrations`;
-- DROP TABLE `agent_chat_sessions`;
-- 5. 其余独立旧业务表
-- DROP TABLE `metadata_glossary_terms`;
-- DROP TABLE `metadata_fine_reports`;
-- DROP TABLE `system_training_records`;
-- DROP TABLE `system_prompt_templates`;
