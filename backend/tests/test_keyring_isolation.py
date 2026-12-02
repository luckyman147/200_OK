"""No test may reach the person's real saved sign-in (Windows Credential Manager / macOS Keychain)."""
import keyring


def test_tests_run_against_a_throwaway_keyring_not_the_real_one():
    name = type(keyring.get_keyring()).__name__
    assert name == "ThrowawayKeyring", f"tests would read or delete the real saved sign-in through {name}"


def test_deleting_a_secret_in_a_test_leaves_nothing_behind_in_the_real_store():
    keyring.set_password("council-test-only", "probe", "x")
    keyring.delete_password("council-test-only", "probe")
    assert keyring.get_password("council-test-only", "probe") is None
