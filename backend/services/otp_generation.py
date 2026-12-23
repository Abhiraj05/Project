import secrets

# Generates a six-digit verification code.
def generate_otp():
    return str(secrets.randbelow(900000) + 100000)


# creates otp key
def otp_key(email):
    return f"otpkey:{email}"


def password_reset_token_key(token):
    return f"password-reset-token:{token}"
