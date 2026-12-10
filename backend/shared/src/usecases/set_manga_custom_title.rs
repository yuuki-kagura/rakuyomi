use crate::{database::Database, model::MangaId};
use anyhow::{anyhow, Result};

const MAX_TITLE_CHARS: usize = 300;

/// Sets the title shown for a manga in the library. A blank title clears it,
/// so the source's title is shown again.
pub async fn set_manga_custom_title(
    db: &Database,
    manga_id: MangaId,
    custom_title: Option<String>,
) -> Result<()> {
    let custom_title = custom_title
        .as_deref()
        .map(str::trim)
        .filter(|title| !title.is_empty());

    if let Some(title) = custom_title {
        if title.chars().count() > MAX_TITLE_CHARS {
            return Err(anyhow!(
                "Title is longer than {MAX_TITLE_CHARS} characters."
            ));
        }
    }

    db.upsert_manga_custom_title(&manga_id, custom_title).await
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn stored_title(db: &Database, manga_id: &MangaId) -> Option<String> {
        sqlx::query_scalar::<_, Option<String>>(
            "SELECT custom_title FROM manga_state WHERE source_id = ? AND manga_id = ?",
        )
        .bind(manga_id.source_id().value())
        .bind(manga_id.value())
        .fetch_one(&*db.pool.read().await)
        .await
        .unwrap()
    }

    #[tokio::test]
    async fn trims_saves_and_clears_custom_title() {
        let dir = tempfile::tempdir().unwrap();
        let db = Database::new(&dir.path().join("test.db")).await.unwrap();
        let manga_id = MangaId::from_strings("source".to_string(), "manga".to_string());

        set_manga_custom_title(&db, manga_id.clone(), Some("  My Title ".into()))
            .await
            .unwrap();
        assert_eq!(
            stored_title(&db, &manga_id).await.as_deref(),
            Some("My Title")
        );

        set_manga_custom_title(&db, manga_id.clone(), Some("   ".into()))
            .await
            .unwrap();
        assert_eq!(stored_title(&db, &manga_id).await, None);

        assert!(
            set_manga_custom_title(&db, manga_id.clone(), Some("x".repeat(301)))
                .await
                .is_err()
        );
    }
}
