CREATE INDEX `idx_conversation_summaries_last_modified_time` ON `conversation_summaries`(`last_modified_time`);

CREATE INDEX `idx_conversation_summaries_last_user_input_time` ON `conversation_summaries`(`last_user_input_time`);

CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL) WITHOUT ROWID;

CREATE TABLE `conversation_summaries` (`conversation_id` text,`title` text NOT NULL DEFAULT "",`preview` text NOT NULL DEFAULT "",`step_count` integer NOT NULL DEFAULT 0,`last_modified_time` datetime NOT NULL,`workspace_uris` text NOT NULL,`status` text NOT NULL DEFAULT "",`source` text NOT NULL DEFAULT "",`project_id` text NOT NULL DEFAULT "",`agent_name` text NOT NULL DEFAULT "",`parent_conversation_id` text NOT NULL DEFAULT "",`nesting_depth` integer NOT NULL DEFAULT 0,`battle_id` text NOT NULL DEFAULT "",`winning_conversation_id` text NOT NULL DEFAULT "",`not_fully_idle` numeric NOT NULL DEFAULT false,`killed` numeric NOT NULL DEFAULT false,`last_user_input_time` datetime NOT NULL,`last_user_input_step_index` integer NOT NULL DEFAULT -1,`app_data_dir` text NOT NULL DEFAULT "",`raw_summary` blob,`group_id` text NOT NULL DEFAULT "",PRIMARY KEY (`conversation_id`));

CREATE VIRTUAL TABLE conversations_fts USING fts5(
			conversation_id UNINDEXED,
			chunk_index UNINDEXED,
			chunk_first_step UNINDEXED,
			chunk_last_step UNINDEXED,
			last_modified_time UNINDEXED,
			step_count UNINDEXED,
			last_step_created_at UNINDEXED,
			archived UNINDEXED,
			user_step_byte_offsets UNINDEXED,
			agent_step_byte_offsets UNINDEXED,
			title,
			workspace,
			project,
			user_body,
			agent_body,
			tokenize = 'unicode61 remove_diacritics 2',
			prefix = '1 2 3'
		);

CREATE TABLE 'conversations_fts_config'(k PRIMARY KEY, v) WITHOUT ROWID;

CREATE TABLE 'conversations_fts_content'(id INTEGER PRIMARY KEY, c0, c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11, c12, c13, c14);

CREATE TABLE 'conversations_fts_data'(id INTEGER PRIMARY KEY, block BLOB);

CREATE TABLE 'conversations_fts_docsize'(id INTEGER PRIMARY KEY, sz BLOB);

CREATE TABLE 'conversations_fts_idx'(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID;

CREATE TABLE search_schema_version (
			version INTEGER PRIMARY KEY
		);

