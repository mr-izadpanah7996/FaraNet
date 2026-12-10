from aiogram import Router

from .start import router as start_router
from .admin import router as admin_router
from .proxy import router as proxy_router
from .config import router as config_router
from .clean_ip import router as clean_ip_router
from .discount import router as discount_router
from .referral import router as referral_router
from .vip import router as vip_router

# روتر مادر مرکزی که تمام هندلرهای ربات را در خود تجمیع می‌کند
main_router = Router(name="main_router")

# ترتیب اتصال روترها بر اساس اولویت پردازش آپدیت‌ها:
# ۱. start: مدیریت /start، دکمه سراسری «❌ انصراف» و تایید اسپانسر
# ۲. admin: دستورات و استیت‌های پنل مدیریت
# ۳. روترهای بخش‌های مختلف کاربران
main_router.include_routers(
    start_router,
    admin_router,
    proxy_router,
    config_router,
    clean_ip_router,
    discount_router,
    referral_router,
    vip_router,
)

__all__ = ["main_router"]

