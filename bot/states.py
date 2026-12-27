from aiogram.fsm.state import State, StatesGroup


class AdminStates(StatesGroup):
    """
    وضعیت‌های چندمرحله‌ای (FSM) پنل مدیریت ادمین.

    کلیدهای استاندارد ذخیره در state.update_data:
    - source_type (str): نوع کانال منبع ('proxy' | 'config')
    - sponsor_chat_id (str): شناسه عددی یا یوزرنیم کانال اسپانسر
    - sponsor_title (str): عنوان کانال اسپانسر (دریافت خودکار از تلگرام)
    - broadcast_from_chat_id (int): آیدی چت مبدا پیام همگانی
    - broadcast_message_id (int): آیدی پیام همگانی برای کپی به کاربران
    """

    # ۱. افزودن کانال منبع برای اسکرپر
    waiting_for_source_type = State()
    waiting_for_source_identifier = State()

    # ۲. افزودن کانال اسپانسر برای قفل عضویت اجباری
    # (عنوان کانال خودکار از تلگرام خوانده می‌شود؛ فقط در صورت خصوصی بودن لینک دعوت پرسیده می‌شود)
    waiting_for_sponsor_chat_id = State()
    waiting_for_sponsor_invite_link = State()

    # ۳. شارژ مخزن کانفیگ‌های اضطراری (ویژه پاداش زیرمجموعه‌گیری)
    waiting_for_emergency_configs = State()

    # ۴. ارسال پیام همگانی به تمام کاربران
    waiting_for_broadcast_content = State()
    waiting_for_broadcast_confirm = State()


class UserSupportStates(StatesGroup):
    """وضعیت تعاملی کاربر برای ارسال مستقیم پیام/سوال به پشتیبانی"""

    waiting_for_support_message = State()


class SubscriptionStates(StatesGroup):
    """
    وضعیت‌های چندمرحله‌ای (FSM) کاربر در بخش «خرید اشتراک V2Ray از ما».

    کلیدهای استاندارد ذخیره در state.update_data:
    - plan_id (int): شناسه پلن انتخاب‌شده از جدول subscription_plans
    - duration_months (int): مدت‌زمان سرویس انتخاب‌شده (1 | 2 | 3)
    - order_id (int): شناسه یکتای سفارش ثبت‌شده در جدول orders پس از تایید نام سرویس
    """

    # ۱. دریافت نام انگلیسی سرویس (فقط حروف و اعداد انگلیسی، حداکثر ۱۰ کاراکتر)
    waiting_for_service_name = State()

    # ۲. دریافت رسید واریزی کاربر (عکس، متن یا فایل داکیومنت)
    waiting_for_receipt = State()


class AdminOrderStates(StatesGroup):
    """
    وضعیت‌های چندمرحله‌ای (FSM) ادمین برای تحویل/رد سفارش‌ها و مدیریت تعرفه‌ها و شماره کارت‌ها.

    کلیدهای استاندارد ذخیره در state.update_data:
    - order_id (int): شناسه یکتای سفارش قفل‌شده برای تحویل یا رد
    - order_user_id (int): آیدی عددی کاربر سفارش (جهت یادآوری؛ هنگام ارسال مجدداً از دیتابیس خوانده می‌شود)
    - order_msg_chat_id (int): آیدی چت پیام کارت سفارش در پنل ادمین (اختیاری، برای آپدیت وضعیت دکمه‌ها)
    - order_msg_id (int): آیدی پیام کارت سفارش در پنل ادمین (اختیاری، برای آپدیت وضعیت دکمه‌ها)
    - plan_id (int): شناسه پلن انتخاب‌شده برای ویرایش قیمت یا نام
    - new_plan_duration (int): مدت‌زمان پلن جدید (1 | 2 | 3)
    - new_plan_name (str): نام پلن جدید پیش از دریافت قیمت
    """

    # ۱. تحویل مستقیم سرویس (لینک سابکریشن، کانفیگ، عکس QR، ویس یا فایل) برای یک سفارش خاص
    waiting_for_service_delivery = State()

    # ۲. دریافت دلیل رد سفارش برای ارسال به کاربر
    waiting_for_rejection_reason = State()

    # ۳. ویرایش پویای تعرفه‌ها
    waiting_for_plan_price = State()
    waiting_for_plan_name = State()

    # ۴. افزودن پلن جدید
    waiting_for_new_plan_duration = State()
    waiting_for_new_plan_name = State()
    waiting_for_new_plan_price = State()

    # ۵. ویرایش متن شماره کارت‌های فعال
    waiting_for_payment_cards = State()

    