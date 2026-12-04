import unittest

from auth import hash_password, read_session, role_allows, sign_session, verify_password


class AuthTests(unittest.TestCase):
    def test_password_round_trip_and_tampered_cookie(self):
        stored = hash_password("correct-horse")
        self.assertTrue(verify_password("correct-horse", stored))
        self.assertFalse(verify_password("wrong", stored))
        self.assertFalse(verify_password("", stored))
        token = sign_session({"username": "ada", "role": "operator", "exp": 9_999_999_999}, "secret")
        self.assertEqual(read_session(token, "secret")["username"], "ada")
        self.assertIsNone(read_session(token, "other-secret"))
        self.assertIsNone(read_session(token + "x", "secret"))
        self.assertTrue(role_allows("admin", "operator"))
        self.assertTrue(role_allows("operator", "viewer"))
        self.assertFalse(role_allows("viewer", "operator"))
        self.assertFalse(role_allows("operator", "admin"))


if __name__ == "__main__":
    unittest.main()
