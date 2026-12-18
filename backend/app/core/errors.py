class AppError(Exception):
    status_code = 400


class LoginError(AppError):
    USER_NOT_FOUND = "LOGIN_USER_NOT_FOUND"
    BAD_PASSWORD = "LOGIN_BAD_PASSWORD"
    BAD_CREDENTIALS = "LOGIN_BAD_CREDENTIALS"


class InvalidRefreshToken(AppError):
    status_code = 401

    def __init__(self):
        super().__init__("INVALID_REFRESH_TOKEN")


class ValidationError(AppError):
    status_code = 400


class ForbiddenError(AppError):
    status_code = 403


class NotFoundError(AppError):
    status_code = 404


class ConflictError(AppError):
    status_code = 409


class CallPresenceExpiredError(ConflictError):
    code = "call_presence_expired"
    context = {}

class InternalError(AppError):
    status_code = 500
