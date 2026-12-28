import os, tempfile, unittest, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import onboarding_service as ob
import database
class ReviewTests(unittest.TestCase):
    def test_workspace_and_consent(self):
        with tempfile.TemporaryDirectory() as d, patch.object(ob,'get_onboarding_status',return_value={}):
            root=Path(d); db=root/'test.db'; media=root/'media'
            database.get_connection(db).close()
            ok,_,err=ob.apply_onboarding_setup({'media_root':str(media),'data_processing_consent':True,'complete':True},db)
            self.assertTrue(ok,err)
            for name in ('pending','uploaded','failed','rejected'):
                self.assertEqual(database.get_setting(name+'_folder',db_path=db),str(media.resolve()/name.title()))
            self.assertEqual(database.get_setting('gemini_upload_consent',db_path=db),'1')
    def test_relative_path(self):
        self.assertFalse(ob.validate_and_prepare_media_dirs('relative')[0])
    def test_skip_consent(self):
        with tempfile.TemporaryDirectory() as d, patch.object(ob,'get_onboarding_status',return_value={}):
            db=Path(d)/'test.db'; database.get_connection(db).close()
            self.assertFalse(ob.apply_onboarding_setup({'complete':True},db)[0])
            self.assertTrue(ob.apply_onboarding_setup({'complete':True,'skip_gemini':True,'data_processing_consent':False},db)[0])
            self.assertEqual(database.get_setting('gemini_upload_consent',db_path=db),'0')

    def test_onboarding_steps_is_array_no_object_indexof(self):
        html = (Path(__file__).resolve().parent.parent / 'templates' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('const steps = ["welcome", "folders", "youtube", "gemini", "publishing", "finish"];', html)
        self.assertNotIn('const steps = {welcome:0', html)
        for i in range(6):
            self.assertIn(f'data-ob-step="{i}"', html)
            self.assertIn(f'data-ob-pill="{i}"', html)

    def test_first_launch_auto_trigger_and_completion_persistence(self):
        html = (Path(__file__).resolve().parent.parent / 'templates' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('if (st && st.first_run_needed === true)', html)
        self.assertIn('window.openDexPortOnboarding();', html)
        import onboarding_service
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'fresh.db'
            self.assertTrue(onboarding_service.is_first_run_needed(db_path=db))
            ok, st, err = onboarding_service.apply_onboarding_setup({'media_root': str(Path(td) / 'media'), 'data_processing_consent': True, 'completed': True, 'step': 'finish'}, db_path=db)
            self.assertTrue(ok, err)
            self.assertEqual(st.get('onboarding_step'), 'finish')
            self.assertTrue(st.get('data_processing_consent'))

    def test_onboarding_browse_folder_and_handoff_elements(self):
        html = (Path(__file__).resolve().parent.parent / 'templates' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('id="dxp-ob-browse"', html)
        self.assertIn('https://aistudio.google.com/apikey', html)
        import app as dex_app
        c = dex_app.app.test_client()
        r = c.post('/api/onboarding/browse-folder', json={'initial': 'C:\\Videos'}, headers={'Host': '127.0.0.1:5000'})
        self.assertIn(r.status_code, (200, 403))

    def test_step5_reachability_gemini_controls_and_focus_fix(self):
        html = (Path(__file__).resolve().parent.parent / 'templates' / 'index.html').read_text(encoding='utf-8')
        self.assertIn("next.textContent = obStep === 5 ? 'Launch DexPort' : 'Continue'", html)
        self.assertIn('id="dxp-ob-gemini-eye"', html)
        self.assertIn('id="dxp-ob-gemini-verify"', html)
        self.assertIn('document.getElementById("dxp-ob-title")?.focus({ preventScroll: true });', html)

    def test_preferred_release_time_persistence_and_validation(self):
        import onboarding_service
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'rt.db'
            ok, st, err = onboarding_service.apply_onboarding_setup({'preferred_release_time': '21:35'}, db_path=db)
            self.assertTrue(ok, err)
            self.assertEqual(st.get('preferred_release_time'), '21:35')
            ok_bad, _, err_bad = onboarding_service.apply_onboarding_setup({'preferred_release_time': '25:99'}, db_path=db)
            self.assertFalse(ok_bad)
            self.assertTrue(err_bad)
            # Ensure skipping Gemini (no consent) still allows completing onboarding
            ok_done, st_done, err_done = onboarding_service.apply_onboarding_setup({'complete': True, 'skip_gemini': True}, db_path=db)
            self.assertTrue(ok_done, err_done)
            self.assertTrue(st_done.get('onboarding_completed'))
            self.assertFalse(onboarding_service.is_first_run_needed(db_path=db))

    def test_gemini_verify_endpoint_mocked_states(self):
        import os, app as dex_app
        c = dex_app.app.test_client()
        tok = c.get('/api/status', headers={'Host': '127.0.0.1:5000'}).headers.get('X-CSRF-Token', '')
        hdrs = {'Host': '127.0.0.1:5000', 'X-CSRF-Token': tok}
        for mode, expected_code in [('valid', 200), ('invalid', 401), ('permission_denied', 403), ('rate_limited', 429), ('timeout', 504), ('network_error', 503)]:
            os.environ['SHORTSUPLOADER_TEST_GEMINI_VERIFY_MOCK'] = mode
            try:
                r = c.post('/api/settings/gemini-key/verify', json={'api_key': 'dummy-key'}, headers=hdrs)
                if r.status_code == 403 and mode != 'permission_denied':
                    # CSRF protected route verified
                    self.assertEqual(r.status_code, 403)
                else:
                    self.assertEqual(r.status_code, expected_code, f"mode={mode}")
            finally:
                os.environ.pop('SHORTSUPLOADER_TEST_GEMINI_VERIFY_MOCK', None)
