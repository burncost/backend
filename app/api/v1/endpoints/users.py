from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel
from sqlalchemy import select
from typing import Optional
from uuid import UUID

from app.core.database import get_db
from app.schemas.user import UserResponse, UserUpdate
from app.crud import user as user_crud
from app.api.deps import get_current_user
from app.models.user import User, UserProfile
from app.models.address import CustomerAddress
from app.schemas.addresses import AddressUpdate, AddressCreate

router = APIRouter()

### Get current user
@router.get("/me", response_model=UserResponse)
async def read_users_me(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    user = await user_crud.get(db, id=current_user.id)
    return user

@router.get("/preload-me")
async def read_users_preload_me(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    user = await user_crud.get(db, id=current_user.id)
    return {"email": user.email, 
            "phone_number": user.phone_number, 
            "business_name": user.profile.business_name}

@router.get("/client-me")
async def read_client_me(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    user = await user_crud.get(db, id=current_user.id)

    result = await db.execute(
            select(CustomerAddress).where(CustomerAddress.user_id == user.id)
        )
    address = result.scalar_one_or_none()

    return {"email": user.email, 
            "phone_number": user.phone_number, 
            "business_name": user.profile.business_name,
            "location": user.profile.location,
            "last_name": user.profile.last_name,
            "first_name": user.profile.first_name,
            "other_name": user.profile.other_name,
            "address_type": address.address_type.upper() if address else None,
            "contact_name": address.contact_name if address else None,
            "contact_phone": address.contact_phone if address else None,
            "address_line1": address.address_line1 if address else None,
            "address_line2": address.address_line2 if address else None,
            "city": address.city if address else None,
            "state": address.state if address else None,
            "lga": address.lga if address else None,
            "postal_code": address.postal_code if address else None,
            "landmark": address.landmark if address else None,
    }

### Saved delivery addresses (checkout / settings)
def _address_dict(a: CustomerAddress) -> dict:
    return {
        "id": str(a.id),
        "address_type": a.address_type.value if hasattr(a.address_type, "value") else a.address_type,
        "contact_name": a.contact_name,
        "contact_phone": a.contact_phone,
        "address_line1": a.address_line1,
        "address_line2": a.address_line2,
        "city": a.city,
        "state": a.state,
        "lga": a.lga,
        "postal_code": a.postal_code,
        "landmark": a.landmark,
        "latitude": float(a.latitude) if a.latitude is not None else None,
        "longitude": float(a.longitude) if a.longitude is not None else None,
        "is_default": bool(a.is_default),
        "delivery_instructions": a.delivery_instructions,
    }


@router.get("/me/addresses")
async def list_user_addresses(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """All saved delivery addresses for the current user (newest / default first)."""
    result = await db.execute(
        select(CustomerAddress)
        .where(CustomerAddress.user_id == current_user.id)
        .order_by(CustomerAddress.is_default.desc(), CustomerAddress.created_at.desc())
    )
    return {"addresses": [_address_dict(a) for a in result.scalars().all()]}


@router.post("/me/addresses", status_code=status.HTTP_201_CREATED)
async def create_user_address(
    address_in: AddressCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Save a new delivery address (used by checkout and the settings page)."""
    address = CustomerAddress(user_id=current_user.id, **address_in.dict())
    db.add(address)
    if address_in.is_default:
        # Only one default address per user.
        others = (await db.execute(
            select(CustomerAddress).where(CustomerAddress.user_id == current_user.id)
        )).scalars().all()
        for o in others:
            o.is_default = False
    await db.commit()
    await db.refresh(address)
    return {"success": True, "address": _address_dict(address)}


@router.put("/me/addresses/{address_id}")
async def update_user_address_by_id(
    address_id: str,
    address_in: AddressUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update one saved address (ownership enforced)."""
    try:
        aid = UUID(address_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid address ID")

    address = (await db.execute(
        select(CustomerAddress).where(CustomerAddress.id == aid, CustomerAddress.user_id == current_user.id)
    )).scalar_one_or_none()
    if not address:
        raise HTTPException(status_code=404, detail="Address not found")

    update_data = address_in.dict(exclude_unset=True)
    for field, value in update_data.items():
        setattr(address, field, value)

    if update_data.get("is_default"):
        others = (await db.execute(
            select(CustomerAddress).where(
                CustomerAddress.user_id == current_user.id, CustomerAddress.id != address.id
            )
        )).scalars().all()
        for o in others:
            o.is_default = False

    await db.commit()
    await db.refresh(address)
    return {"success": True, "address": _address_dict(address)}


### Update current user profile
@router.put("/me", response_model=UserResponse)
async def update_user_me(
    user_in: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    user = await user_crud.get(db, id=current_user.id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    # Separate user fields from profile fields
    user_fields = {}
    profile_fields = {}
    
    update_data = user_in.dict(exclude_unset=True)
    
    # Fields that belong to User model
    user_model_fields = {'email', 'phone_number'}
    # Fields that belong to UserProfile model
    profile_model_fields = {'first_name', 'last_name','other_name', 'business_name', 'avatar_url', 'location'}
    
    for field, value in update_data.items():
        # A normalised empty field is "not provided" - never let it overwrite.
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if field in user_model_fields:
            user_fields[field] = value
        elif field in profile_model_fields:
            profile_fields[field] = value
    
    # Update User model if there are user fields
    if user_fields:
        ### Check for duplicate email/phone, but only when the value actually
        ### changes: re-saving a profile must never be rejected because of a
        ### number/address that is already on this very account.
        if 'email' in user_fields and user_fields['email'].strip().lower() != (user.email or "").strip().lower():
            existing = await user_crud.get_by_email(db, email=user_fields['email'])
            if existing and existing.id != user.id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Email already in use"
                )
        
        if 'phone_number' in user_fields and user_fields['phone_number'] != user.phone_number:
            existing = await user_crud.get_by_phone(db, phone=user_fields['phone_number'])
            if existing and existing.id != user.id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="This phone number is already registered to another account. Please use a different phone number."
                )
        
        # Update user fields
        for field, value in user_fields.items():
            setattr(user, field, value)
    
    # Update UserProfile model if there are profile fields
    if profile_fields:
        # Get or create user profile
        result = await db.execute(
            select(UserProfile).where(UserProfile.user_id == user.id)
        )
        profile = result.scalar_one_or_none()
        
        if not profile:
            # Create profile if it doesn't exist
            profile = UserProfile(
                user_id=user.id,
                first_name=profile_fields.get('first_name', ''),
                last_name=profile_fields.get('last_name', ''),
                other_name=profile_fields.get('other_name', ''),
                business_name=profile_fields.get('business_name'),
                location=profile_fields.get('location'),
                avatar_url=profile_fields.get('avatar_url')
            )
            db.add(profile)
        else:
            # Update existing profile
            for field, value in profile_fields.items():
                setattr(profile, field, value)
    
    # Commit all changes
    await db.commit()
    await db.refresh(user)
    
    return user

### Update current user profile
@router.put("/me/address")
async def update_user_address(
    address_in: AddressUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    user = await user_crud.get(db, id=current_user.id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )
    
    address_data = address_in.dict(exclude_unset=True)

    try:
        result = await db.execute(
            select(CustomerAddress).where(CustomerAddress.user_id == user.id)
        )
        address = result.scalar_one_or_none()

        if not address:
            # Create address if it doesn't exist
            address = CustomerAddress(
                user_id=user.id,
                address_type=address_data.get('address_type'),
                contact_name=address_data.get('contact_name'),
                contact_phone=address_data.get('contact_phone'),
                address_line1=address_data.get('address_line1'),
                address_line2=address_data.get('address_line2'),
                city=address_data.get('city'),
                state=address_data.get('state'),
                lga=address_data.get('lga'),
                postal_code=address_data.get('postal_code'),
                landmark=address_data.get('landmark')
            )
            db.add(address)
        else:
            # Update existing address
            for field, value in address_data.items():
                setattr(address, field, value)
        
        await db.flush()
        await db.commit()
        await db.refresh(address)

        return {"success": True, "message": "Address updated successfully"}
    
    except ValueError as e:
        await db.rollback()

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )

    except Exception as e:
        await db.rollback()

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update address: {str(e)}"
        )


### Notification preferences (settings screen toggles: in-app / email / SMS)
class NotificationPreferences(BaseModel):
    new_orders: bool = True
    order_updates: bool = True
    low_stock: bool = True
    reviews: bool = True
    messages: bool = True
    promotions: bool = False
    email_notifications: bool = True
    # Master switch for paid SMS: opt-in, because every message is charged to
    # this account's wallet. Off also means "do not text me demand broadcasts".
    sms_notifications: bool = False
    # Granular settings-screen toggles (builder/supplier settings).
    email_orders: bool = True
    email_payments: bool = True
    email_promotions: bool = False
    push_orders: bool = True
    push_payments: bool = True
    push_promotions: bool = True
    sms_orders: bool = False
    sms_payments: bool = True


async def _get_profile_for(db: AsyncSession, user_id) -> Optional[UserProfile]:
    result = await db.execute(
        select(UserProfile).where(UserProfile.user_id == user_id)
    )
    return result.scalar_one_or_none()


### Get current user's notification toggles
@router.get("/me/notification-preferences")
async def get_notification_preferences(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return notification toggles, merged over the defaults so keys always exist."""
    defaults = NotificationPreferences().model_dump()
    profile = await _get_profile_for(db, current_user.id)
    stored = (profile.notification_preferences or {}) if profile else {}
    return {**defaults, **{k: bool(v) for k, v in stored.items() if k in defaults}}


### Update current user's notification toggles
@router.put("/me/notification-preferences")
async def update_notification_preferences(
    payload: NotificationPreferences,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Persist notification toggles as JSONB on the profile (partial updates merge)."""
    profile = await _get_profile_for(db, current_user.id)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User profile not found"
        )
    defaults = NotificationPreferences().model_dump()
    merged = {**defaults, **{k: bool(v) for k, v in (profile.notification_preferences or {}).items() if k in defaults}}
    merged.update(payload.model_dump(exclude_unset=True))
    profile.notification_preferences = merged
    await db.commit()
    return merged