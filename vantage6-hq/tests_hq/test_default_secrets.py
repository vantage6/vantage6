import unittest
from types import SimpleNamespace
from unittest.mock import patch

from vantage6.hq import HQApp

STRONG_ENV = {
    "KEYCLOAK_ADMIN_PASSWORD": "a-strong-password",
    "KEYCLOAK_ADMIN_CLIENT_SECRET": "a-strong-secret",
}


def _hq_app(config: dict) -> HQApp:
    app = object.__new__(HQApp)
    app.ctx = SimpleNamespace(
        config={
            "uri": "postgresql://vantage6:strong@db:5432/vantage6",
            "rabbitmq": {"uri": "amqp://rabbitmquser:strong@rabbitmq:5672/vantage6"},
        }
        | config
    )
    return app


class TestRefuseDefaultSecrets(unittest.TestCase):
    def test_strong_secrets_are_accepted(self):
        with patch.dict("os.environ", STRONG_ENV):
            _hq_app({}).refuse_default_secrets()

    def test_default_secrets_are_refused_in_production(self):
        cases = {
            "Keycloak admin password": ({"KEYCLOAK_ADMIN_PASSWORD": "admin"}, {}),
            "Keycloak admin client secret": (
                {"KEYCLOAK_ADMIN_CLIENT_SECRET": "myadminclientsecret"},
                {},
            ),
            "database password": (
                {},
                {"uri": "postgresql://vantage6:vantage6@db:5432/vantage6"},
            ),
            "RabbitMQ password": (
                {},
                {
                    "rabbitmq": {
                        "uri": "amqp://rabbitmquser:rabbitmquserpassword@rabbitmq/v6"
                    }
                },
            ),
        }
        for name, (env, config) in cases.items():
            with (
                self.subTest(name),
                patch.dict("os.environ", STRONG_ENV | env),
                self.assertRaisesRegex(ValueError, name),
            ):
                _hq_app(config).refuse_default_secrets()

    def test_default_secrets_are_allowed_outside_production(self):
        with patch.dict(
            "os.environ", STRONG_ENV | {"KEYCLOAK_ADMIN_PASSWORD": "admin"}
        ):
            _hq_app({"production": False}).refuse_default_secrets()

    def test_encoded_password_is_decoded(self):
        with (
            patch.dict("os.environ", STRONG_ENV),
            self.assertRaisesRegex(ValueError, "database password"),
        ):
            _hq_app(
                {"uri": "postgresql://vantage6:%76antage6@db/vantage6"}
            ).refuse_default_secrets()
