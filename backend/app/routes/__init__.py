from fastapi import APIRouter

from app.routes.health import router as health_router
from app.routes.auth_preregistration import router as auth_preregister_router
from app.routes.user import router as users_me_router
from app.routes.account_deletion import router as account_deletion_router
from .psychologists import router as psychologists_router
from .admin import router as admin_router
from .psychologist_rating import router as psychologist_rating_router
from .patient_assignment import router as patient_assignment_router
from .slot import router as slot_router
from .call import router as call_router
from app.routes.auth_login import router as auth_login_router
from app.routes.auth_password_reset import router as auth_password_reset_router

api = APIRouter(prefix="/api/v1")
from app.billing.routes import router as billing_router
api.include_router(billing_router)

# health
api.include_router(health_router)

#preregister
api.include_router(auth_preregister_router)

#users
api.include_router(users_me_router)
api.include_router(account_deletion_router)

#psychologists
api.include_router(psychologists_router)

#relationship
api.include_router(patient_assignment_router)

#rating
api.include_router(psychologist_rating_router)

#slots
api.include_router(slot_router)

#login
api.include_router(auth_login_router)

#password reset
api.include_router(auth_password_reset_router)

#call
api.include_router(call_router)

#admin
api.include_router(admin_router)
