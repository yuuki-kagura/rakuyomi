-- Add user-chosen display title for a manga in the library.
-- NULL means "use the title from the source".
ALTER TABLE manga_state ADD COLUMN custom_title TEXT NULL;
