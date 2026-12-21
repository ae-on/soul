-- =============================================================================
-- Миграция 016: источник перехода (utm_source) для QR/deep-link регистрации.
-- Deep-link: /start reg_<source> (например, reg_studio, reg_t5, reg_instagram).
-- =============================================================================

ALTER TABLE users
    ADD COLUMN utm_source VARCHAR(64) DEFAULT NULL COMMENT 'Источник перехода (utm)';
