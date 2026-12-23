from fastapi import status, HTTPException
from fastapi import APIRouter
from schemas.contact_schema import ContactSchema
from services.email_service import create_mail, contact_body

router = APIRouter(prefix="/public",
                   tags=["Agent"])


@router.post("/contact")
async def send_feedback(contact: ContactSchema):
    """send the submitted feedback to the configured email queue."""
    try:
        email_body = contact_body(
            contact.email,
            ", ".join(contact.category),
            contact.feedback,
        )
        await create_mail(contact.subject, contact.email, email_body)

        return {"message": "feedback sent successfully !"}

    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="failed to send feedback email !",
        ) from exc
