"""Actual chapter selection SQL against temporary local fixtures, never staging."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import psycopg
from psycopg.conninfo import conninfo_to_dict
from fastapi import HTTPException
import main

URL = os.getenv('CHAPTER_PDF_TEST_DATABASE_URL', '')
if URL and sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


@unittest.skipUnless(URL, 'Set CHAPTER_PDF_TEST_DATABASE_URL to local student_timetable_test')
class ChapterPdfSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        details = conninfo_to_dict(URL)
        if details.get('host') not in ('localhost', '127.0.0.1') or details.get('dbname') != 'student_timetable_test':
            raise RuntimeError('Chapter SQL fixtures require local student_timetable_test')
        self.db = await psycopg.AsyncConnection.connect(URL)
        await self.db.execute('''
            CREATE TEMP TABLE sgs_class_master (class_id bigint, class_name text, academic_year text, record_status text);
            CREATE TEMP TABLE sgs_subject_master (subject_id bigint, class_id bigint, subject_name text);
            CREATE TEMP TABLE sgs_chapter_master (chapter_id bigint, subject_id bigint, chapter_no int,
                chapter_name text, record_status text);
            CREATE TEMP TABLE sgs_file_storage_metadata (file_id bigint, entity_id bigint,
                entity_type text, file_name text, file_url text, created_at timestamp, record_status text, is_textbook bool);
            INSERT INTO sgs_class_master VALUES (18,'9th Grade','2026-27','Active'),(19,'9','2026-27','Active');
            INSERT INTO sgs_subject_master VALUES (26,18,'Science'),(27,19,'Science');
            INSERT INTO sgs_chapter_master VALUES
                (40,26,4,'Chapter 4','Active'),(41,26,5,'Image only','Active'),
                (42,27,6,'Other section','Active');
            INSERT INTO sgs_file_storage_metadata VALUES
                (4,40,'CHAPTER_STUDY_MATERIAL','Chapter 4.pdf','s3://bucket/chapter-40.pdf','2026-07-29','Active',true),
                (25,40,'CHAPTER_STUDY_MATERIAL','Admin screenshot.png','s3://bucket/admin.png','2026-11-06','Active',false),
                (26,40,'CHAPTER_STUDY_MATERIAL','Inactive.pdf','s3://bucket/inactive.pdf','2026-11-07','Inactive',true),
                (27,41,'CHAPTER_STUDY_MATERIAL','Other screenshot.png','s3://bucket/other.png','2026-11-08','Active',false),
                (29,42,'CHAPTER_STUDY_MATERIAL','Peer.pdf','s3://bucket/peer.pdf','2026-11-09','Active',true);
        ''')

        @asynccontextmanager
        async def connection():
            yield self.db

        self.patches = [patch.object(main, 'get_connection', connection),
                        patch.object(main, 'fetch_student_with_class', AsyncMock(return_value={'class_id':18})),
                        patch.object(main, 'create_material_urls', return_value=('https://example.test/chapter.pdf', 'https://example.test/download.pdf'))]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in reversed(self.patches):
            p.stop()
        await self.db.close()

    async def test_older_pdf_wins_over_newer_screenshot_and_inactive_pdf(self):
        row = await main.get_chapter_content(chapter_id=40, email='student@example.com')
        self.assertEqual(row['pdf_url'], 's3://bucket/chapter-40.pdf')
        self.assertEqual(row['file_name'], 'Chapter 4.pdf')
        self.assertIn('view_url', row)
        main.create_material_urls.assert_called_once_with('s3://bucket/chapter-40.pdf', 'Chapter 4.pdf')
        rows = await (await self.db.execute('SELECT count(*) FROM sgs_file_storage_metadata')).fetchone()
        self.assertEqual(rows[0], 5)

    async def test_no_pdf_hides_chapter_and_rejects_viewer(self):
        await self.db.execute('DELETE FROM sgs_file_storage_metadata WHERE file_id=4')
        with self.assertRaises(HTTPException) as error:
            await main.get_chapter_content(chapter_id=40, email='student@example.com')
        self.assertEqual(error.exception.status_code, 404)
        result = await main.get_chapter_content_list(class_id=18, subject_id=26, email='student@example.com')
        self.assertEqual(result['chapters'], [])
        main.create_material_urls.assert_not_called()

    async def test_textbook_and_quiz_respect_class_filter(self):
        listed = await main.get_chapter_content_list(class_id=18, subject_id=26, email='student@example.com', textbooks=True)
        self.assertEqual([row['chapter_id'] for row in listed['chapters']], [40])
        quiz = await main.get_quiz_chapters(email='student@example.com', subject_id=26)
        self.assertEqual([row['chapter_id'] for row in quiz['chapters']], [40])
        self.assertEqual((await main.fetch_chapter_for_quiz(40, 18))['subject_id'], 26)
        with self.assertRaises(HTTPException):
            await main.fetch_chapter_for_quiz(42, 18)

    async def test_study_material_keeps_non_textbook_attachments(self):
        chapters = await main.get_chapter_content_list(
            class_id=18, subject_id=26, email='student@example.com', study_material_only=True
        )
        self.assertEqual([row['chapter_id'] for row in chapters['chapters']], [40, 41])
        result = await main.get_study_materials(chapter_id=40, subject_id=None, email='student@example.com')
        self.assertEqual([row['file_id'] for row in result['materials']], [25])
        by_subject = await main.get_study_materials(chapter_id=None, subject_id=26, email='student@example.com')
        self.assertEqual({row['file_id'] for row in by_subject['materials']}, {25, 27})
        other_class = await main.get_study_materials(chapter_id=None, subject_id=27, email='student@example.com')
        self.assertEqual(other_class['materials'], [])

    async def test_pdf_without_filename_uses_url_extension_and_newest_pdf(self):
        await self.db.execute("INSERT INTO sgs_file_storage_metadata VALUES (28,40,'CHAPTER_STUDY_MATERIAL',NULL,'s3://bucket/latest.PDF','2026-11-09','Active',false)")
        row = await main.get_chapter_content(chapter_id=40, email='student@example.com')
        self.assertEqual(row['pdf_url'], 's3://bucket/latest.PDF')
        main.create_material_urls.assert_called_once_with('s3://bucket/latest.PDF', 'Chapter 4.pdf')
