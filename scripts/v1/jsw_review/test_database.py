import json
from unittest import TestCase
from unittest.mock import Mock

from scripts.v1.jsw_review import database


class ReviewCredentialsTests(TestCase):
    def test_create_once_and_reuse(self):
        ssm = Mock()
        values = database.parameter(ssm, exists=False)
        put = ssm.put_parameter.call_args.kwargs
        self.assertEqual((put["Name"], put["Type"], put["Overwrite"]), (database.PARAMETER, "SecureString", False))
        ssm.get_parameter.return_value = {"Parameter": put}
        self.assertEqual(database.parameter(ssm, exists=True), values)
        self.assertNotEqual(values["upstream_password"], values["client_password"])
        ssm.put_parameter.assert_called_once()

    def test_foreign_owner_and_credential_reuse_fail_closed(self):
        ssm = Mock()
        values = database.parameter(ssm, exists=False)
        for change in ({"owner": ""}, {"role": "other"}, {"client_password": values["upstream_password"]}):
            with self.subTest(field=list(change)):
                ssm.get_parameter.return_value = {
                    "Parameter": {"Type": "SecureString", "Value": json.dumps({**values, **change})}
                }
                with self.assertRaises(RuntimeError):
                    database.parameter(ssm, exists=True)
        ssm.put_parameter.assert_called_once()
