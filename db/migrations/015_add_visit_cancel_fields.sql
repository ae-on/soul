-- =============================================================================
-- Миграция 015: поля отмены отметки посещения (cancelled_by / cancelled_at).
-- Нужны для unmark_visit (снятие отметки преподавателем/админом).
-- =============================================================================

ALTER TABLE visits
    ADD COLUMN cancelled_by INT UNSIGNED DEFAULT NULL COMMENT 'Кто отменил отметку (users.id)',
    ADD COLUMN cancelled_at DATETIME DEFAULT NULL COMMENT 'Когда отменена отметка';
