import os
import re
import unittest

os.environ['AUTO_INIT_DB'] = 'false'
os.environ['SECRET_KEY'] = 'unit-test-session-secret-with-at-least-32-characters'

from flaskr import create_app, db
from flaskr.auth.users import validate_user_details
from sqlalchemy import text
from werkzeug.security import check_password_hash, generate_password_hash


class AuthenticationTest(unittest.TestCase):
    def setUp(self):
        self.app = create_app(
            {
                'AUTO_INIT_DB': False,
                'SQLALCHEMY_DATABASE_URI': 'sqlite:///:memory:',
                'SECRET_KEY': 'test-only-secret-key-0123456789x',
                'TESTING': True,
            }
        )
        with self.app.app_context():
            db.session.execute(text("ATTACH DATABASE ':memory:' AS genius"))
            db.session.execute(
                text(
                    """
                    CREATE TABLE genius.app_users (
                        user_id INTEGER PRIMARY KEY,
                        username VARCHAR(64) NOT NULL,
                        display_name VARCHAR(120) NOT NULL,
                        password_hash VARCHAR(255) NOT NULL,
                        is_admin BOOLEAN NOT NULL DEFAULT FALSE,
                        is_active BOOLEAN NOT NULL DEFAULT TRUE,
                        session_version INTEGER NOT NULL DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            db.session.execute(
                text(
                    """
                    INSERT INTO genius.app_users (
                        user_id, username, display_name, password_hash, is_admin, is_active
                    ) VALUES
                        (1, 'admin', 'Admin User', :admin_hash, TRUE, TRUE),
                        (2, 'operator', 'Operator User', :operator_hash, FALSE, TRUE)
                    """
                ),
                {
                    'admin_hash': generate_password_hash('admin-test-password'),
                    'operator_hash': generate_password_hash('operator-test-password'),
                },
            )
            db.session.commit()
        self.admin_client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def _csrf_token(self, client):
        page = client.get('/auth/login').get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def _login(self, client, username, password):
        response = client.post(
            '/auth/login',
            data={
                'csrf_token': self._csrf_token(client),
                'username': username,
                'password': password,
            },
        )
        return response

    def test_application_redirects_anonymous_requests_to_login(self):
        response = self.admin_client.get('/')

        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.location)

    def test_initial_registration_closes_after_creating_the_first_admin(self):
        with self.app.app_context():
            db.session.execute(text('DELETE FROM genius.app_users'))
            db.session.commit()
        client = self.app.test_client()

        login_page = client.get('/auth/login')
        self.assertEqual(login_page.status_code, 302)
        self.assertIn('/auth/setup', login_page.location)
        setup_page = client.get('/auth/setup')
        self.assertEqual(setup_page.status_code, 200)
        csrf_token = re.search(
            r'name="csrf_token" value="([^"]+)"',
            setup_page.get_data(as_text=True),
        ).group(1)
        setup_data = {
            'csrf_token': csrf_token,
            'username': 'first-admin',
            'display_name': 'First Admin',
            'password': 'abcd',
            'password_confirmation': 'abcd',
        }

        created = client.post('/auth/setup', data=setup_data)
        self.assertEqual(created.status_code, 302)
        self.assertTrue(created.location.endswith('/auth/login'))
        repeated_setup = client.get('/auth/setup')
        self.assertEqual(repeated_setup.status_code, 302)
        self.assertTrue(repeated_setup.location.endswith('/auth/login'))
        repeated_post = client.post('/auth/setup', data=setup_data)
        self.assertEqual(repeated_post.status_code, 302)

        with self.app.app_context():
            first_user = db.session.execute(
                text(
                    """
                    SELECT username, password_hash, is_admin
                    FROM genius.app_users
                    """
                )
            ).mappings().one()
        self.assertEqual(first_user['username'], 'first-admin')
        self.assertTrue(first_user['is_admin'])
        self.assertTrue(check_password_hash(first_user['password_hash'], 'abcd'))

    def test_application_rejects_a_short_session_secret(self):
        with self.assertRaises(RuntimeError):
            create_app({'AUTO_INIT_DB': False, 'SECRET_KEY': 'dev'})

    def test_password_minimum_is_four_characters(self):
        self.assertIsNotNone(validate_user_details('operator', 'Operator', 'abc'))
        self.assertIsNone(validate_user_details('operator', 'Operator', 'abcd'))

    def test_invalid_and_blocked_users_cannot_start_a_session(self):
        invalid_response = self._login(self.admin_client, 'admin', 'incorrect-password')
        self.assertEqual(invalid_response.status_code, 200)
        self.assertIn('Usuario o contrasena incorrectos', invalid_response.get_data(as_text=True))

        with self.app.app_context():
            db.session.execute(
                text('UPDATE genius.app_users SET is_active = FALSE WHERE user_id = 2')
            )
            db.session.commit()
        blocked_response = self._login(
            self.admin_client,
            'operator',
            'operator-test-password',
        )
        self.assertEqual(blocked_response.status_code, 200)
        self.assertIn('cuenta bloqueada', blocked_response.get_data(as_text=True))

    def test_admin_can_load_user_management_and_user_password_is_hashed(self):
        login_response = self._login(self.admin_client, 'admin', 'admin-test-password')
        self.assertEqual(login_response.status_code, 302)

        response = self.admin_client.get('/config/users')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('Crear usuario', page)
        self.assertIn('Usuarios registrados', page)
        self.assertIn('Bloquear', page)

        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        created = self.admin_client.post(
            '/config/users/create',
            data={
                'csrf_token': csrf_token,
                'username': 'new-user',
                'display_name': 'New User',
                'password': 'abcd',
                'password_confirmation': 'abcd',
            },
        )
        self.assertEqual(created.status_code, 302)
        with self.app.app_context():
            password_hash = db.session.execute(
                text(
                    'SELECT user_id, password_hash FROM genius.app_users WHERE username = :username'
                ),
                {'username': 'new-user'},
            ).mappings().one()
        self.assertNotEqual(password_hash['password_hash'], 'abcd')
        self.assertTrue(
            check_password_hash(password_hash['password_hash'], 'abcd')
        )

        page = self.admin_client.get('/config/users').get_data(as_text=True)
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        updated = self.admin_client.post(
            f"/config/users/{password_hash['user_id']}/update",
            data={
                'csrf_token': csrf_token,
                'username': 'updated-user',
                'display_name': 'Updated User',
            },
        )
        self.assertEqual(updated.status_code, 302)

        page = self.admin_client.get('/config/users').get_data(as_text=True)
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        deleted = self.admin_client.post(
            f"/config/users/{password_hash['user_id']}/delete",
            data={'csrf_token': csrf_token},
        )
        self.assertEqual(deleted.status_code, 302)
        with self.app.app_context():
            remaining_users = db.session.execute(
                text("SELECT COUNT(*) FROM genius.app_users WHERE username = 'updated-user'")
            ).scalar_one()
        self.assertEqual(remaining_users, 0)

    def test_missing_csrf_token_rejects_user_management_changes(self):
        self._login(self.admin_client, 'admin', 'admin-test-password')

        response = self.admin_client.post(
            '/config/users/create',
            data={
                'username': 'new-user',
                'display_name': 'New User',
                'password': 'a-new-secure-password',
                'password_confirmation': 'a-new-secure-password',
            },
        )

        self.assertEqual(response.status_code, 400)

    def test_regular_user_cannot_manage_accounts(self):
        with self.app.app_context():
            db.session.execute(
                text('UPDATE genius.app_users SET is_active = TRUE WHERE user_id = 2')
            )
            db.session.commit()
        user_client = self.app.test_client()
        self._login(user_client, 'operator', 'operator-test-password')

        response = user_client.get('/config/users')

        self.assertEqual(response.status_code, 403)

    def test_blocking_a_user_revokes_its_existing_session(self):
        self._login(self.admin_client, 'admin', 'admin-test-password')
        user_client = self.app.test_client()
        self._login(user_client, 'operator', 'operator-test-password')

        page = self.admin_client.get('/config/users').get_data(as_text=True)
        csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.admin_client.post(
            '/config/users/2/toggle',
            data={'csrf_token': csrf_token, 'is_active': 'false'},
        )
        self.assertEqual(response.status_code, 302)

        protected_page = user_client.get('/')
        self.assertEqual(protected_page.status_code, 302)
        self.assertIn('/auth/login', protected_page.location)


if __name__ == '__main__':
    unittest.main()
