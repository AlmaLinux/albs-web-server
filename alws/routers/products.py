from typing import List, Optional, Union

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
)
from fastapi_sqla import AsyncSessionDependency
from sqlalchemy.ext.asyncio import AsyncSession

from alws.auth import get_current_user
from alws.crud import products, sign_task
from alws.crud.teams import get_teams
from alws.crud.user import get_user
from alws.dependencies import get_async_db_key
from alws.errors import DataNotFoundError, PermissionDenied
from alws.models import User
from alws.perms import actions
from alws.perms.authorization import can_perform
from alws.perms.enforcement import deny
from alws.schemas import (
    product_schema,
    sign_schema,
)

public_router = APIRouter(
    prefix="/products",
    tags=["products"],
)

router = APIRouter(
    prefix='/products',
    tags=['products'],
    dependencies=[Depends(get_current_user)],
)


@public_router.get(
    "/",
    response_model=Union[
        List[product_schema.Product],
        product_schema.ProductResponse,
    ],
)
async def get_products(
    pageNumber: Optional[int] = None,
    search_string: Optional[str] = None,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    return await products.get_products(
        db,
        page_number=pageNumber,
        search_string=search_string,
        builds_limit=products.PRODUCT_BUILDS_LIMIT,
    )


async def _check_product_create(
    db: AsyncSession,
    product: product_schema.ProductCreate,
    user: User,
):
    """
    Only a superuser creates a product on behalf of someone else. A product
    joins the team named after it when that team exists already, so creating
    one must not let a user attach products to a team they can't manage.

    A product that isn't a community one is released by the AlmaLinux
    release planner to the platform production repositories, so only a
    superuser may create one.
    """
    if user.is_superuser:
        return
    if not product.is_community:
        # not deny(): report-only mode must not let this through
        raise PermissionDenied(
            'Only a superuser can create a product that is not a community one'
        )
    product.owner_id = user.id
    existing_teams = await get_teams(db, name=f'{product.name}_team')
    if not existing_teams:
        return
    db_user = await get_user(db, user_id=user.id)
    if not can_perform(existing_teams[0], db_user, actions.UpdateTeam.name):
        deny(
            f'Team {existing_teams[0].name} exists already '
            'and the user cannot manage it',
            check='product:create_in_existing_team',
            user_id=user.id,
        )


@public_router.post("/", response_model=product_schema.Product)
async def create_product(
    product: product_schema.ProductCreate,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(get_current_user),
):
    await _check_product_create(db, product, user)
    db_product = await products.create_product(db, product)
    await sign_task.create_gen_key_task(
        db=db,
        product=db_product,
        user=user,
    )
    return await products.get_products(db, product_id=db_product.id)


@public_router.get("/{product_id}/", response_model=product_schema.Product)
async def get_product(
    product_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
):
    db_product = await products.get_products(
        db,
        product_id=product_id,
        builds_limit=products.PRODUCT_BUILDS_LIMIT,
    )
    if db_product is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product with {product_id=} is not found",
        )
    return db_product


@public_router.post(
    "/add/{build_id}/{product}/",
    response_model=product_schema.ProductOpResult,
)
async def add_to_product(
    product: str,
    build_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(get_current_user),
):
    try:
        await products.modify_product(db, build_id, product, user.id, "add")
        return product_schema.ProductOpResult(
            success=True,
            message=f"Build {build_id} is being added to product {product}",
        )
    except (DataNotFoundError, PermissionDenied):
        raise
    except Exception as exc:
        raise HTTPException(
            detail=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )


@public_router.post(
    "/remove/{build_id}/{product}/",
    response_model=product_schema.ProductOpResult,
)
async def remove_from_product(
    product: str,
    build_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(get_current_user),
):
    try:
        await products.modify_product(db, build_id, product, user.id, "remove")
        return product_schema.ProductOpResult(
            success=True,
            message=(
                f"Build {build_id} is being removed from product {product}"
            ),
        )
    except (DataNotFoundError, PermissionDenied):
        raise
    except Exception as exc:
        raise HTTPException(
            detail=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )


@public_router.delete(
    "/{product_id}/remove/",
    response_model=product_schema.ProductOpResult,
)
async def remove_product(
    product_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(get_current_user),
):
    try:
        await products.remove_product(db, product_id, user.id)
        return product_schema.ProductOpResult(
            success=True,
            message=f"Product with {product_id=} successfully removed",
        )
    except Exception as exc:
        raise HTTPException(
            detail=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )


@router.post(
    '/{product_id}/gen-sign-key/',
    response_model=sign_schema.GenKeyTask,
)
async def create_gen_key_task(
    product_id: int,
    db: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(get_current_user),
):
    product = await products.get_products(db=db, product_id=product_id)
    if not product.is_community:
        raise HTTPException(
            status_code=400,
            detail=(
                f'Product "{product.name}" is not community and '
                'you cannot generate sign key for one'
            ),
        )
    gen_key_task = await sign_task.create_gen_key_task(
        db=db,
        product=product,
        user=user,
    )
    return {
        'id': gen_key_task.id,
        'user_name': user.username,
        'user_email': user.email,
        'product_name': product.name,
    }


@router.post(
    '/{product_id}/add-platforms/',
    status_code=201,
)
async def add_platforms(
    product_id: int,
    platforms: List[product_schema.Platform],
    session: AsyncSession = Depends(AsyncSessionDependency(key=get_async_db_key())),
    user: User = Depends(get_current_user),
):
    """
    Adds new product repositories into a product according to the given platforms
    """
    try:
        await products.add_platform_to_product(
            session=session,
            product_id=product_id,
            platforms=platforms,
            user_id=user.id,
        )
    except Exception as exc:
        raise HTTPException(
            detail=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
