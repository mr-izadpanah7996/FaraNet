from aiogram import Router

from .start import router as start_router
from .admin import router as admin_router
from .admin_orders import router as orders_router
from .subscription import router as subscription_router
from .support import router as support_router
from .proxy import router as proxy_router
from .config import router as config_router
from .clean_ip import router as clean_ip_router
from .dns import router as dns_router
from .referral import router as referral_router

# روتر مادر مرکزی که تمام هندلرهای ربات را در خود تجمیع می‌کند
main_router = Router(name="main_router")

# ترتیب اتصال روترها بر اساس اولویت پردازش آپدیت‌ها:
# ۱. start: مدیریت /start، دکمه سراسری «❌ انصراف» و تایید اسپانسر
# ۲. admin و admin_orders: پنل مدیریت، تحویل/رد سفارش‌ها و ویرایش تعرفه/کارت
# ۳. subscription و support: فرایند خرید اشتراک و ارتباط با پشتیبانی
# ۴. سایر بخش‌های کاربری
main_router.include_routers(
    start_router,
    admin_router,
    orders_router,
    subscription_router,
    support_router,
    proxy_router,
    config_router,
    clean_ip_router,
    dns_router,
    referral_router,
)

__all__ = ["main_router"]

