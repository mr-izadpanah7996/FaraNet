from aiogram.fsm.state import State, StatesGroup


class AdminStates(StatesGroup):
    """
    وضعیت‌های چندمرحله‌ای (FSM) پنل مدیریت ادمین.

    کلیدهای استاندارد ذخیره در state.update_data:
    - source_type (str): نوع کانال منبع ('proxy' | 'config' | 'discount')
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

    