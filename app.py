"""减脂记录 Agent 的 FastAPI 后端。

启动（仅本机）：python -m uvicorn app:app --host 127.0.0.1 --port 8000 --reload
启动（局域网）：python -m uvicorn app:app --host 0.0.0.0 --port 8000
访问：http://127.0.0.1:8000

数据库结构变更后如果只想保留旧数据：
    直接启动即可，init_db() 会自动补充缺失字段。
如果需要清空所有测试数据、从头开始：
    停止服务，删除同目录下的 agent_test.db，再重新启动。
"""

import base64
import calendar
import io
import json
import math
import os
import time
import wave
import re
import shutil
import socket
import sqlite3
import sys
import threading
import urllib.parse
import urllib.request
import uuid
from collections import Counter, defaultdict
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAI
from pydantic import BaseModel, SecretStr

# Windows 下通过管道/重定向运行时，默认可能用 GBK 输出，统一成 UTF-8。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_URL = "https://api.deepseek.com"
MODEL = "deepseek-chat"
MAX_TOOL_ROUNDS = 5

# 对话历史滑动窗口：只把最近 10 条 user/assistant 消息带回模型（约 5 轮）。
# system prompt 和 tools 定义每轮仍然完整发送。
MAX_HISTORY_MESSAGES = 10

AI_ESTIMATE_DISCLAIMER = "这是估算，不是秤量值；知道实际克数可以在记录里改。"

BASE_DIR = Path(__file__).resolve().parent
# 运行数据目录：本地默认代码目录；Render/Railway 用 DOULV_DATA_DIR
# 指向持久磁盘（例如 /var/data），这样 SQLite 和照片不会随重新部署丢失。
DATA_DIR = Path(
    os.environ.get("DOULV_DATA_DIR", str(BASE_DIR))
).expanduser().resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(
    os.environ.get("DOULV_DB_PATH", str(DATA_DIR / "agent_test.db"))
).expanduser().resolve()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
# 测试脚本可把它设为 SQLite URI（例如共享缓存的内存库）来隔离测试数据。
DB_URI = None
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
VOSK_MODEL_DIR = Path(
    os.environ.get(
        "DOULV_VOSK_MODEL",
        str(BUNDLE_DIR / "models" / "vosk-model-small-cn-0.22"),
    )
).expanduser().resolve()
VOSK_MODEL_URL = "https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip"
UPLOAD_DIR = Path(
    os.environ.get("DOULV_UPLOAD_DIR", str(DATA_DIR / "uploads"))
).expanduser().resolve()
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# 进入真实使用阶段：服务重启不再清理当天数据。
RESET_TODAY_ON_START = False

# 新用户/默认用户的初始预算与热量目标。
DEFAULT_MONTHLY_FOOD_BUDGET = 600.0
DAILY_KCAL_TARGET = 1800

# 中国居民膳食指南 / DRIs 2023 / 成人肥胖食养指南 2024 的简化计算参数。
# 低活动（sedentary）成年男女维持体重能量参考值，其他活动水平
# 以低活动为 1.0 按比例推算。
BASE_EER_KCAL = {"male": 2150.0, "female": 1700.0}
ACTIVITY_FACTORS = {
    "sedentary": 1.00,
    "light": 1.10,
    "moderate": 1.25,
    "active": 1.40,
}
CUT_KCAL_DEFICIT = 500
MIN_CUT_KCAL = {"male": 1200, "female": 1000}
PROTEIN_ENERGY_RATIO = 0.18
FAT_ENERGY_RATIO = 0.25
CARB_ENERGY_RATIO = 0.57

# 目标模式：减脂 / 增肌 / 保持。增肌采用小幅能量盈余，
# 保持直接按 EER 维持；比例是简化估算，不替代专业营养处方。
GOAL_MODES = {
    "fat_loss": "减脂",
    "muscle_gain": "增肌",
    "maintain": "保持",
}
GOAL_KCAL_ADJUST = {
    "fat_loss": -CUT_KCAL_DEFICIT,
    "muscle_gain": 250,
    "maintain": 0,
}
GOAL_MACRO_RATIOS = {
    "fat_loss": (0.18, 0.25, 0.57),
    "muscle_gain": (0.25, 0.25, 0.50),
    "maintain": (0.18, 0.27, 0.55),
}

# 铁、钙、锌的每日目标参考值（mg）。
MICRONUTRIENT_TARGETS = {
    "male": {"iron": 12.0, "calcium": 800.0, "zinc": 12.5},
    "female": {"iron": 18.0, "calcium": 800.0, "zinc": 7.5},
}
# 只有 high/medium/low 等级，估算时按每餐代表性摄入量折算。
# 这些数值只用于方向性提示，不替代食物成分表或医学检测。
MICRONUTRIENT_LEVEL_MG = {
    "iron": {"high": 5.0, "medium": 2.0, "low": 0.5},
    "calcium": {"high": 300.0, "medium": 150.0, "low": 50.0},
    "zinc": {"high": 4.0, "medium": 2.0, "low": 0.5},
}
MICRONUTRIENT_LABELS = {"iron": "铁", "calcium": "钙", "zinc": "锌"}

# 机会成本提醒参数。这里只做方向性、具象化估算，不声称是精确运动消耗。
LIGHT_MEAL_BASELINE_KCAL = 400
RUN_KCAL_PER_MIN = 7.5
SNACK_QUOTA_RATIO = 0.3
HIGH_RISK_FOOD_WORDS = (
    "炸鸡", "奶茶", "火锅", "烧烤", "蛋糕", "甜品", "冰淇淋", "可乐",
    "雪碧", "薯条", "汉堡", "披萨", "麻辣烫", "夜宵", "油条", "奶油",
)

# 减脂期“每元性价比”以每元蛋白质为主要指标，同时保留每元热量作参考。
VALUE_PROTEIN_HIGH = 2.0
VALUE_PROTEIN_MID = 1.0

# 连续达标后的轻量装扮。阈值按“连续记录且未超标”的天数计算。
OUTFIT_LEVELS = (
    {"level": 0, "name": "基础豆绿", "min_days": 0},
    {"level": 1, "name": "小围巾", "min_days": 3},
    {"level": 2, "name": "棒球帽", "min_days": 7},
    {"level": 3, "name": "运动徽章", "min_days": 14},
    {"level": 4, "name": "星星花环", "min_days": 30},
)

# 各场景只推一条短建议，避免回复变成长篇清单。
SCENE_GUIDANCE = {
    "class": "上课/自习时每 50 分钟起身活动 2-3 分钟；加餐优先无糖酸奶、牛奶或水果，少喝含糖饮料。",
    "workout": "训练后 30-60 分钟补一份蛋白质（牛奶、鸡蛋或鸡胸）+ 适量主食；补水优先白水。",
    "eat": "先吃蔬菜，再吃蛋白质，最后吃主食；慢一点，吃到七八分饱。",
    "sleep": "睡前 2-3 小时尽量不再进食；尽量睡够 7 小时，睡眠不足会让人更想吃高糖高油。",
    "park": "快走 20-30 分钟就是很好的日常活动；带水，少买含糖饮料。",
}
SCENE_LABELS = {
    "class": "上课",
    "workout": "健身",
    "eat": "吃饭",
    "sleep": "睡觉",
    "park": "逛公园",
}
# 3D 形象状态同步接口返回的动作名，与前端低模骨骼动作一一对应。
SCENE_ACTIONS = {
    "class": "sit_study",
    "workout": "lift_dumbbell",
    "eat": "hold_tray",
    "sleep": "lie_sleep",
    "park": "walk",
    "idle": "idle_breathe",
}
VALID_SCENES = set(SCENE_ACTIONS)

# 与前端 detectScene 保持同一优先级：越早出现的关键词优先。
SCENE_RULES = (
    ("park", ("公园", "散步", "走走", "遛弯", "逛街", "晒太阳", "出门逛")),
    ("sleep", ("睡觉", "睡了", "晚安", "困了", "休息", "躺平", "熬夜")),
    ("workout", ("健身", "运动", "跑步", "锻炼", "撸铁", "游泳", "骑车", "瑜伽", "跳绳", "打球")),
    ("class", ("上课", "学习", "自习", "图书馆", "考试", "写作业", "上班", "开会")),
    (
        "eat",
        (
            "吃了", "吃饭", "吃个", "喝完", "喝个", "奶茶", "炸鸡", "火锅",
            "食堂", "早餐", "午餐", "晚餐", "宵夜", "吊龙", "牛肉", "面条",
            "米饭", "咖啡", "零食", "暴食",
        ),
    ),
)

# 小科普只使用权威指南/机构口径，不编造论文标题或具体研究数字。
RESEARCH_TIPS = {
    "protein": {
        "tip": "减脂期蛋白质吃够，有助于保住肌肉、增加饱腹感；可以把一部分主食换成鸡蛋、牛奶、豆制品或瘦肉。",
        "source": "《中国居民膳食指南（2022）》与《成人肥胖食养指南（2024年版）》",
    },
    "veg": {
        "tip": "每餐先吃蔬菜，有助于增加饱腹感、控制总能量；每天蔬菜不少于 300g，深色蔬菜占一半。",
        "source": "《中国居民膳食指南（2022）》",
    },
    "sugar": {
        "tip": "含糖饮料是很容易被忽略的液体热量；用白水、无糖茶或纯牛奶替代，更利于控制体重。",
        "source": "WHO 游离糖建议与《成人肥胖食养指南（2024年版）》",
    },
    "sleep": {
        "tip": "睡眠不足会影响食欲调节，第二天更容易想吃高糖高油；尽量保持 7 小时左右睡眠。",
        "source": "《成人肥胖食养指南（2024年版）》",
    },
    "exercise": {
        "tip": "餐后散步 10-20 分钟，或每周 2-3 次抗阻训练，都有助于增加活动量和保留肌肉。",
        "source": "WHO 身体活动指南与 ACSM 身体活动立场声明",
    },
    "budget": {
        "tip": "食堂一荤两素通常比外卖更容易控制油盐和预算；把外卖当作偶尔选项，而不是默认。",
        "source": "《中国居民膳食指南（2022）》均衡餐盘原则",
    },
    "general": {
        "tip": "减脂的核心是可持续的能量缺口：不必追求完美，先把每一餐的蔬菜和蛋白质补齐。",
        "source": "《成人肥胖食养指南（2024年版）》",
    },
}


# 每日科普：只引用指南/机构公开口径，不编造论文标题或具体研究数字。
SCIENCE_ARTICLES = [
    {
        "topic": "protein",
        "level": 1,
        "title": "蛋白质吃够，减脂反而更稳",
        "tag": "饱腹感 · 保肌肉",
        "paragraphs": [
            "减脂不是越少吃越好。蛋白质能增加饱腹感，也有助于在能量缺口下尽量保住肌肉。",
            "《中国居民膳食指南（2022）》建议常吃鱼、禽、蛋、瘦肉和豆制品；"
            "《成人肥胖食养指南（2024年版）》也强调减重期要保证优质蛋白。"
            "可以把每餐一个掌心大小的蛋白质先安排好，再决定主食和菜量。",
        ],
        "source": "《中国居民膳食指南（2022）》《成人肥胖食养指南（2024年版）》",
    },
    {
        "topic": "sugar",
        "level": 1,
        "title": "含糖饮料，是最容易被忽略的热量",
        "tag": "液体热量 · 游离糖",
        "paragraphs": [
            "WHO 建议成年人每天游离糖摄入最好控制在总能量的 10% 以内，"
            "降到 5% 以下对健康更有益。",
            "一杯全糖奶茶的糖和热量，往往抵得上一顿正餐的主食。"
            "把它换成白水、无糖茶或纯牛奶，是最省力的减脂动作之一，"
            "也不需要你饿肚子。",
        ],
        "source": "WHO 游离糖摄入指南；《成人肥胖食养指南（2024年版）》",
    },
    {
        "topic": "veg",
        "level": 1,
        "title": "每餐先吃菜，吃到七八分饱更容易",
        "tag": "膳食纤维 · 餐盘顺序",
        "paragraphs": [
            "《中国居民膳食指南（2022）》建议每天蔬菜 300-500g，深色蔬菜占一半，"
            "膳食纤维有助于增强饱腹感和维持肠道健康。",
            "先吃菜，再吃蛋白质，最后吃主食。同样的菜量，更容易在七八分饱时停下来，"
            "餐后血糖也会更平稳。",
        ],
        "source": "《中国居民膳食指南（2022）》",
    },
    {
        "topic": "sodium",
        "level": 2,
        "title": "盐和酱料里的隐形钠，比你想象的多",
        "tag": "钠盐 · 水肿",
        "paragraphs": [
            "指南建议成人每天食盐不超过 5g。外卖、火锅蘸料、腌制品和酱包，"
            "是隐形钠的主要来源。",
            "钠偏高时容易水肿，第二天体重波动不代表长胖。点外卖备注少盐少酱，"
            "汤底少喝，第二天多喝水和吃含钾的蔬菜水果。",
        ],
        "source": "《中国居民膳食指南（2022）》",
    },
    {
        "topic": "sleep",
        "level": 1,
        "title": "睡不够，第二天更想吃高糖高油",
        "tag": "睡眠 · 食欲调节",
        "paragraphs": [
            "睡眠不足会影响食欲调节，第二天更容易被高能量食物吸引。"
            "指南建议成人每天保持 7-8 小时睡眠。",
            "睡前 2-3 小时尽量不再进食；比起强行早睡，固定起床时间通常更容易坚持。",
        ],
        "source": "《成人肥胖食养指南（2024年版）》《中国居民膳食指南（2022）》",
    },
    {
        "topic": "exercise",
        "level": 2,
        "title": "抗阻训练，帮你在减脂期保住肌肉",
        "tag": "力量训练 · 基础代谢",
        "paragraphs": [
            "WHO 建议成人每周至少 150 分钟中等强度有氧活动，"
            "并进行 2 次以上肌肉力量训练。",
            "减脂期只做有氧容易掉肌肉；每周 2-3 次深蹲、俯卧撑或弹力带训练，"
            "配合足量蛋白质，体型会更紧致，基础代谢也更容易维持。",
        ],
        "source": "WHO 身体活动与久坐行为指南；ACSM 身体活动立场声明",
    },
    {
        "topic": "speed",
        "level": 3,
        "title": "一周瘦多少，才算合理",
        "tag": "减重速度 · 可持续",
        "paragraphs": [
            "《成人肥胖食养指南（2024年版）》建议减重速度不宜过快，"
            "通常每周 0.5-1kg 更可持续。",
            "掉得太快往往伴随肌肉和水分流失，也更容易反弹。"
            "把目标定在 3-6 个月减 5%-10% 体重，比追求一周暴瘦更稳。",
        ],
        "source": "《成人肥胖食养指南（2024年版）》",
    },
    {
        "topic": "walk",
        "level": 1,
        "title": "餐后散步 10-20 分钟，比吃完就躺好",
        "tag": "日常活动 · 餐后血糖",
        "paragraphs": [
            "餐后散步能增加日常活动量，帮助控制餐后血糖波动，"
            "也比“吃完就躺”对肠胃更友好。",
            "不需要换运动服，饭后慢慢走 10-20 分钟就算数；"
            "一天累计 6000-8000 步，已经是很不错的日常活动量。",
        ],
        "source": "《中国居民膳食指南（2022）》；WHO 身体活动指南",
    },
    {
        "topic": "oil",
        "level": 3,
        "title": "同样一份菜，做法不同热量能差一倍",
        "tag": "烹饪方式 · 隐形油",
        "paragraphs": [
            "清蒸、白灼、炖煮通常比油炸、干锅、红烧更省油。"
            "指南建议少油烹饪，优先选择蒸、煮、炖、凉拌。",
            "点外卖时优先选少油做法，把汤底和酱汁分开，"
            "能实打实降低一餐的能量密度，而不必吃得很少。",
        ],
        "source": "《中国居民膳食指南（2022）》",
    },
    {
        "topic": "breakfast",
        "level": 2,
        "title": "规律进餐，比“不吃晚饭”更可持续",
        "tag": "三餐规律 · 反弹",
        "paragraphs": [
            "指南强调三餐规律、定时定量。长期跳过正餐，"
            "容易在晚上出现报复性进食，反而更难控制总量。",
            "如果早上不饿，可以先从一杯牛奶或无糖酸奶加一个鸡蛋开始，"
            "别用甜饮料代替早餐。",
        ],
        "source": "《中国居民膳食指南（2022）》《成人肥胖食养指南（2024年版）》",
    },
]


def detect_scene(text: str | None) -> str | None:
    """从用户文本中检测 3D 场景，返回 None 表示保持当前场景。"""
    source = str(text or "")
    best: tuple[str, int] | None = None
    for mode, words in SCENE_RULES:
        for word in words:
            index = source.find(word)
            if index >= 0 and (best is None or index < best[1]):
                best = (mode, index)
    return best[0] if best else None

GROUNDING_STEPS = {
    5: "先深呼吸，告诉我你现在眼前看到的 5 样东西是什么？",
    4: "现在，去摸 4 样你身边的东西，感觉一下它们的温度和材质。",
    3: "仔细听，你现在能听到的 3 种声音是什么？",
    2: "能闻到周围的 2 种气味吗？",
    1: "最后，喝一口水或者感受嘴里 1 种味道。",
}

FIVE_D_STEPS = {
    1: {
        "title": "延迟",
        "instruction": (
            "先给自己 10-15 分钟再决定。现在不要打开外卖软件，"
            "把手机放远一点，设一个计时器。"
        ),
    },
    2: {
        "title": "分心",
        "instruction": (
            "在这 10-15 分钟里做一件能占住注意力的小事："
            "洗脸、整理桌面、听两首歌，或者下楼走一圈。"
        ),
    },
    3: {
        "title": "离开环境",
        "instruction": (
            "如果还是很想吃，先离开当前环境，去走廊、楼下或便利店"
            "走一小圈，让身体换个场景。"
        ),
    },
    4: {
        "title": "判断饥饿类型",
        "instruction": (
            "回来后判断一下：现在是胃真的饿了，还是情绪在找出口？"
            "可以问自己“如果现在不吃，10 分钟后会怎样？”"
        ),
    },
    5: {
        "title": "决定",
        "instruction": (
            "最后再决定。如果决定吃，就选一份、慢慢吃、不评判；"
            "如果决定不吃，也给自己一句肯定。"
        ),
    },
}

FOOD_TABLE = {
    "黄焖鸡": {
        "kcal": 700, "protein_g": 35, "carb_g": 80, "fat_g": 25,
        "protein_level": 1, "sodium": 2, "veg": 0,
        "iron": "medium", "calcium": "low", "zinc": "medium",
    },
    "食堂一荤两素": {
        "kcal": 650, "protein_g": 28, "carb_g": 75, "fat_g": 22,
        "protein_level": 1, "sodium": 1, "veg": 1,
        "iron": "medium", "calcium": "medium", "zinc": "medium",
    },
    "奶茶": {
        "kcal": 400, "protein_g": 3, "carb_g": 60, "fat_g": 14,
        "protein_level": 0, "sodium": 0, "veg": 0,
        "iron": "low", "calcium": "medium", "zinc": "low",
    },
    "炸鸡": {
        "kcal": 500, "protein_g": 25, "carb_g": 35, "fat_g": 28,
        "protein_level": 1, "sodium": 2, "veg": 0,
        "iron": "medium", "calcium": "low", "zinc": "medium",
    },
    "鸡蛋灌饼": {
        "kcal": 400, "protein_g": 14, "carb_g": 45, "fat_g": 16,
        "protein_level": 1, "sodium": 2, "veg": 0,
        "iron": "medium", "calcium": "low", "zinc": "medium",
    },
    "鸭血": {
        "kcal": 120, "protein_g": 12, "carb_g": 5, "fat_g": 1,
        "protein_level": 2, "sodium": 1, "veg": 0,
        "iron": "high", "calcium": "low", "zinc": "medium",
    },
    "瘦牛肉": {
        "kcal": 250, "protein_g": 26, "carb_g": 0, "fat_g": 15,
        "protein_level": 2, "sodium": 1, "veg": 0,
        "iron": "high", "calcium": "low", "zinc": "high",
    },
    "牛奶": {
        "kcal": 150, "protein_g": 7, "carb_g": 12, "fat_g": 8,
        "protein_level": 1, "sodium": 0, "veg": 0,
        "iron": "low", "calcium": "high", "zinc": "medium",
    },
    "豆腐": {
        "kcal": 120, "protein_g": 9, "carb_g": 4, "fat_g": 6,
        "protein_level": 1, "sodium": 0, "veg": 0,
        "iron": "medium", "calcium": "high", "zinc": "medium",
    },
}

# 手动记录用的常见食物库：每 100g 的估算值，用于按用户填写的克数换算。
# 数据参考《中国食物成分表》常见品类与市售包装营养标签，属于估算值。
MANUAL_FOODS = [
    # name, category, kcal, protein, carb, fat, portion_g, portion_label, aliases, flags
    ("白米饭", "主食", 116, 2.6, 25.9, 0.3, 150, "一碗", ("米饭",), ()),
    ("糙米饭", "主食", 111, 2.6, 23.0, 0.9, 150, "一碗", ("糙米",), ("whole_grain",)),
    ("蛋炒饭", "主食", 188, 5.4, 27.5, 6.2, 250, "一盘", ("炒饭",), ()),
    ("面条（煮）", "主食", 110, 3.5, 22.0, 0.5, 200, "一碗", ("面条", "面"), ()),
    ("牛肉面", "主食", 140, 6.0, 22.0, 3.0, 350, "一碗", (), ("sodium",)),
    ("馒头", "主食", 223, 7.0, 47.0, 1.1, 100, "一个", ("白馒头",), ()),
    ("猪肉包子", "主食", 250, 7.5, 35.0, 9.0, 100, "一个", ("包子",), ()),
    ("猪肉饺子", "主食", 240, 9.0, 28.0, 10.0, 200, "十个", ("饺子", "水饺"), ()),
    ("白粥", "主食", 46, 1.1, 9.9, 0.1, 300, "一碗", ("粥", "稀饭"), ()),
    ("燕麦粥", "主食", 70, 2.5, 12.0, 1.5, 250, "一碗", ("燕麦",), ("whole_grain",)),
    ("全麦面包", "主食", 247, 9.0, 41.0, 4.0, 80, "两片", ("全麦",), ("whole_grain",)),
    ("红薯", "主食", 86, 1.6, 20.0, 0.1, 200, "一个", ("地瓜",), ("veg", "whole_grain")),
    ("玉米", "主食", 112, 4.0, 22.0, 1.2, 200, "一根", (), ("veg", "whole_grain")),
    ("土豆", "主食", 77, 2.0, 17.0, 0.1, 200, "一个", ("马铃薯",), ("veg", "whole_grain")),
    ("鸡胸肉", "肉类", 133, 24.0, 0.0, 5.0, 150, "一块", ("鸡胸",), ()),
    ("鸡腿肉", "肉类", 181, 20.0, 0.0, 11.0, 150, "一个", ("鸡腿",), ()),
    ("红烧肉", "肉类", 478, 9.0, 3.0, 49.0, 100, "一小份", (), ()),
    ("猪瘦肉", "肉类", 143, 20.0, 1.5, 6.0, 150, "一份", ("猪肉", "瘦肉"), ()),
    ("牛肉（瘦）", "肉类", 106, 20.0, 1.0, 2.5, 150, "一份", ("牛肉", "瘦牛肉"), ()),
    ("羊肉", "肉类", 203, 19.0, 0.0, 14.0, 150, "一份", (), ()),
    ("鱼肉", "水产", 100, 18.0, 0.0, 3.0, 150, "一份", ("鱼",), ()),
    ("三文鱼", "水产", 208, 20.0, 0.0, 13.0, 120, "一份", (), ()),
    ("虾", "水产", 93, 18.0, 1.0, 1.0, 150, "一份", ("虾仁",), ()),
    ("鸡蛋", "蛋类", 144, 13.0, 1.0, 10.0, 50, "一个", ("水煮蛋",), ()),
    ("煎蛋", "蛋类", 200, 13.0, 1.0, 16.0, 55, "一个", (), ()),
    ("豆腐", "豆制品", 84, 8.0, 4.0, 4.0, 150, "一块", (), ("calcium",)),
    ("豆浆", "豆制品", 31, 3.0, 1.5, 1.6, 250, "一杯", (), ()),
    ("牛奶", "奶制品", 54, 3.3, 5.0, 2.8, 250, "一杯", (), ("calcium",)),
    ("酸奶", "奶制品", 72, 2.5, 9.3, 2.7, 150, "一杯", (), ("calcium",)),
    ("无糖酸奶", "奶制品", 60, 3.5, 5.0, 3.0, 150, "一杯", (), ("calcium",)),
    ("清炒青菜", "蔬菜", 50, 1.5, 4.0, 3.0, 200, "一盘", ("青菜", "炒青菜"), ("veg",)),
    ("西兰花", "蔬菜", 34, 2.8, 7.0, 0.4, 200, "一盘", (), ("veg",)),
    ("番茄炒蛋", "家常菜", 90, 5.0, 5.0, 6.0, 250, "一盘", ("西红柿炒蛋",), ("veg",)),
    ("麻婆豆腐", "家常菜", 120, 8.0, 6.0, 8.0, 250, "一份", (), ("sodium",)),
    ("宫保鸡丁", "家常菜", 190, 15.0, 8.0, 12.0, 250, "一份", (), ("sodium",)),
    ("鱼香肉丝", "家常菜", 180, 13.0, 9.0, 11.0, 250, "一份", (), ("sodium",)),
    ("鸡胸沙拉", "蔬菜", 110, 9.0, 5.0, 6.0, 250, "一份", ("沙拉",), ("veg",)),
    ("黄焖鸡", "快餐", 160, 8.0, 18.0, 7.0, 400, "一份", (), ("sodium",)),
    ("炸鸡", "快餐", 280, 18.0, 10.0, 19.0, 150, "一份", (), ("fried", "sodium")),
    ("汉堡", "快餐", 250, 12.0, 25.0, 12.0, 200, "一个", (), ("sodium",)),
    ("薯条", "快餐", 312, 3.4, 41.0, 15.0, 120, "一份", (), ("fried", "sodium")),
    ("披萨", "快餐", 266, 11.0, 33.0, 10.0, 150, "一块", (), ("sodium",)),
    ("麻辣烫", "快餐", 120, 7.0, 10.0, 6.0, 500, "一份", (), ("sodium", "veg")),
    ("关东煮", "快餐", 90, 6.0, 7.0, 4.0, 300, "一份", (), ("sodium",)),
    ("食堂一荤两素", "快餐", 130, 6.0, 15.0, 5.0, 450, "一份", (), ("veg",)),
    ("薯片", "零食", 536, 7.0, 53.0, 34.0, 50, "一小包", (), ("fried", "sodium")),
    ("巧克力", "零食", 546, 4.9, 61.0, 31.0, 30, "一块", (), ("sugar",)),
    ("饼干", "零食", 433, 7.0, 70.0, 14.0, 40, "几块", (), ("sugar",)),
    ("辣条", "零食", 400, 9.0, 45.0, 20.0, 50, "一包", (), ("sodium",)),
    ("锅巴", "零食", 490, 7.0, 60.0, 24.0, 50, "一小包", (), ("fried", "sodium")),
    ("坚果", "零食", 600, 20.0, 20.0, 50.0, 30, "一小把", ("混合坚果",), ()),
    ("蛋糕", "甜品", 350, 5.0, 45.0, 16.0, 80, "一块", (), ("sugar",)),
    ("冰淇淋", "甜品", 207, 3.5, 24.0, 11.0, 100, "一个", (), ("sugar",)),
    ("甜甜圈", "甜品", 421, 5.0, 51.0, 22.0, 60, "一个", (), ("sugar", "fried")),
    ("泡芙", "甜品", 300, 4.0, 30.0, 18.0, 50, "一个", (), ("sugar",)),
    ("面包", "甜品", 300, 8.0, 50.0, 8.0, 80, "一个", (), ("sugar",)),
    ("奶茶（全糖）", "饮品", 90, 0.7, 15.0, 3.0, 500, "一杯", ("奶茶",), ("sugar",)),
    ("奶茶（无糖）", "饮品", 25, 0.5, 3.0, 1.0, 500, "一杯", ("无糖奶茶",), ()),
    ("可乐", "饮品", 43, 0.0, 10.6, 0.0, 330, "一罐", (), ("sugar",)),
    ("果汁", "饮品", 45, 0.3, 11.0, 0.1, 250, "一杯", (), ("sugar",)),
    ("拿铁", "饮品", 55, 2.5, 5.0, 3.0, 300, "一杯", (), ("calcium",)),
    ("美式", "饮品", 2, 0.1, 0.0, 0.0, 300, "一杯", (), ()),
    ("无糖茶", "饮品", 1, 0.0, 0.0, 0.0, 500, "一瓶", (), ()),
    ("苹果", "水果", 53, 0.4, 13.7, 0.2, 150, "一个", (), ("veg",)),
    ("香蕉", "水果", 93, 1.4, 22.0, 0.2, 120, "一根", (), ("veg",)),
    ("橙子", "水果", 48, 0.8, 11.1, 0.2, 150, "一个", (), ("veg",)),
    ("蓝莓", "水果", 57, 0.7, 14.0, 0.3, 100, "一小盒", (), ("veg",)),
    ("西瓜", "水果", 31, 0.6, 6.8, 0.1, 300, "一块", (), ("veg",)),
    # ---- 扩充：主食 ----
    ("杂粮饭", "主食", 130, 3.0, 27.0, 1.0, 150, "一碗", ("五谷饭", "杂粮"), ("whole_grain",)),
    ("荞麦面（煮）", "主食", 110, 4.1, 22.0, 0.6, 200, "一碗", ("荞麦面",), ("whole_grain",)),
    ("意大利面（煮）", "主食", 158, 5.8, 30.9, 0.9, 200, "一盘", ("意面",), ()),
    ("小米粥", "主食", 46, 1.4, 9.0, 0.7, 300, "一碗", ("小米",), ()),
    ("紫薯", "主食", 82, 1.5, 18.0, 0.2, 200, "一个", (), ("veg", "whole_grain")),
    ("山药", "主食", 57, 1.9, 12.0, 0.2, 200, "一段", ("淮山",), ("veg",)),
    ("米粉（煮）", "主食", 109, 2.0, 24.0, 0.2, 250, "一碗", ("米粉",), ()),
    ("花卷", "主食", 214, 6.0, 45.0, 1.5, 100, "一个", (), ()),
    # ---- 扩充：肉类、蛋类、水产 ----
    ("鸡翅", "肉类", 202, 17.0, 0.0, 15.0, 100, "一份", ("鸡翅中",), ()),
    ("鸭肉", "肉类", 240, 15.0, 0.0, 19.0, 150, "一份", ("鸭",), ()),
    ("培根", "肉类", 417, 13.0, 1.0, 40.0, 30, "两片", (), ("sodium",)),
    ("牛肉丸", "肉类", 200, 12.0, 10.0, 12.0, 100, "一份", (), ("sodium",)),
    ("猪肉丸", "肉类", 220, 11.0, 10.0, 15.0, 100, "一份", (), ("sodium",)),
    ("鸭蛋", "蛋类", 180, 13.0, 1.0, 13.0, 60, "一个", (), ()),
    ("蛋白", "蛋类", 52, 11.0, 1.0, 0.2, 100, "一份", ("蛋清",), ()),
    ("金枪鱼（水浸）", "水产", 116, 26.0, 0.0, 1.0, 100, "一罐", ("金枪鱼",), ()),
    ("带鱼", "水产", 127, 18.0, 0.0, 5.0, 150, "一份", (), ()),
    ("鱿鱼", "水产", 75, 15.0, 1.0, 1.0, 150, "一份", (), ()),
    # ---- 扩充：豆制品、奶制品 ----
    ("嫩豆腐", "豆制品", 57, 6.0, 2.0, 3.0, 200, "一盒", ("内酯豆腐",), ("calcium",)),
    ("老豆腐", "豆制品", 116, 12.0, 3.0, 7.0, 150, "一块", ("北豆腐",), ("calcium",)),
    ("豆干", "豆制品", 140, 16.0, 5.0, 7.0, 100, "一份", ("香干",), ("calcium",)),
    ("腐竹", "豆制品", 461, 44.0, 22.0, 22.0, 50, "一把", (), ("calcium",)),
    ("希腊酸奶", "奶制品", 97, 9.0, 4.0, 5.0, 150, "一杯", (), ("calcium",)),
    ("奶酪", "奶制品", 328, 25.0, 3.0, 25.0, 20, "一片", (), ("calcium",)),
    ("无糖豆奶", "奶制品", 33, 3.0, 1.5, 1.8, 250, "一杯", ("豆奶",), ()),
    # ---- 扩充：蔬菜 ----
    ("菠菜", "蔬菜", 23, 2.9, 3.6, 0.4, 200, "一盘", (), ("veg",)),
    ("生菜", "蔬菜", 15, 1.4, 2.9, 0.2, 150, "一份", (), ("veg",)),
    ("番茄", "蔬菜", 18, 0.9, 3.9, 0.2, 200, "一个", ("西红柿",), ("veg",)),
    ("黄瓜", "蔬菜", 15, 0.7, 3.6, 0.1, 200, "一根", (), ("veg",)),
    ("胡萝卜", "蔬菜", 41, 0.9, 9.6, 0.2, 150, "一根", (), ("veg",)),
    ("南瓜", "蔬菜", 26, 1.0, 6.5, 0.1, 200, "一份", (), ("veg",)),
    ("冬瓜", "蔬菜", 12, 0.4, 2.6, 0.2, 200, "一份", (), ("veg",)),
    ("香菇", "蔬菜", 26, 2.2, 5.2, 0.3, 100, "一份", (), ("veg",)),
    ("木耳（水发）", "蔬菜", 27, 1.5, 6.0, 0.2, 100, "一份", ("木耳",), ("veg",)),
    ("海带", "蔬菜", 13, 1.2, 2.1, 0.1, 100, "一份", ("海带丝",), ("veg",)),
    ("白菜", "蔬菜", 17, 1.5, 3.2, 0.1, 200, "一份", ("大白菜",), ("veg",)),
    ("芹菜", "蔬菜", 16, 0.8, 3.9, 0.1, 150, "一份", (), ("veg",)),
    ("茄子", "蔬菜", 23, 1.1, 5.4, 0.2, 200, "一根", (), ("veg",)),
    ("莲藕", "蔬菜", 70, 1.9, 17.0, 0.2, 150, "一份", (), ("veg",)),
    # ---- 扩充：家常菜、快餐 ----
    ("清蒸鱼", "家常菜", 105, 18.0, 0.0, 3.0, 200, "一份", ("蒸鱼",), ("sodium",)),
    ("青椒肉丝", "家常菜", 150, 10.0, 7.0, 9.0, 250, "一份", (), ("sodium",)),
    ("西红柿牛腩", "家常菜", 130, 12.0, 6.0, 7.0, 300, "一份", ("番茄牛腩",), ("sodium",)),
    ("蒜蓉西兰花", "家常菜", 60, 3.0, 7.0, 2.0, 200, "一盘", (), ("veg",)),
    ("牛肉粉", "快餐", 120, 6.0, 18.0, 3.0, 400, "一碗", (), ("sodium",)),
    ("便当", "快餐", 150, 7.0, 20.0, 5.0, 450, "一份", (), ("sodium",)),
    ("鸡肉卷", "快餐", 220, 12.0, 25.0, 8.0, 180, "一个", (), ("sodium",)),
    ("烤冷面", "快餐", 180, 6.0, 28.0, 6.0, 200, "一份", (), ("sodium",)),
    ("煎饼果子", "快餐", 250, 8.0, 30.0, 10.0, 200, "一个", (), ("sodium",)),
    # ---- 扩充：零食、甜品、饮品、水果 ----
    ("海苔", "零食", 177, 29.0, 44.0, 4.0, 10, "一小包", (), ("sodium",)),
    ("牛肉干", "零食", 550, 45.0, 20.0, 35.0, 30, "一小包", (), ("sodium",)),
    ("蛋白棒", "零食", 350, 30.0, 30.0, 12.0, 50, "一根", (), ()),
    ("爆米花", "零食", 387, 12.0, 78.0, 4.0, 50, "一小桶", (), ("whole_grain",)),
    ("提拉米苏", "甜品", 300, 5.0, 30.0, 18.0, 100, "一块", (), ("sugar",)),
    ("布丁", "甜品", 120, 3.0, 20.0, 3.0, 100, "一个", (), ("sugar",)),
    ("椰子水", "饮品", 19, 0.7, 3.7, 0.2, 330, "一瓶", (), ()),
    ("运动饮料", "饮品", 25, 0.0, 6.0, 0.0, 500, "一瓶", (), ("sugar",)),
    ("气泡水", "饮品", 0, 0.0, 0.0, 0.0, 330, "一瓶", (), ()),
    ("梨", "水果", 57, 0.4, 15.0, 0.2, 200, "一个", (), ("veg",)),
    ("桃", "水果", 48, 0.9, 12.0, 0.3, 150, "一个", (), ("veg",)),
    ("葡萄", "水果", 69, 0.7, 18.0, 0.2, 150, "一串", (), ("veg",)),
    ("猕猴桃", "水果", 61, 1.1, 15.0, 0.5, 100, "一个", (), ("veg",)),
    ("柚子", "水果", 42, 0.8, 10.0, 0.2, 200, "两瓣", (), ("veg",)),
    ("草莓", "水果", 32, 1.0, 7.0, 0.3, 150, "一小盒", (), ("veg",)),
]


def _build_manual_index():
    index = {}
    for (
        name,
        category,
        kcal,
        protein_g,
        carb_g,
        fat_g,
        portion_g,
        portion_label,
        aliases,
        flags,
    ) in MANUAL_FOODS:
        entry = {
            "name": name,
            "category": category,
            "per_100g": {
                "kcal": float(kcal),
                "protein_g": float(protein_g),
                "carb_g": float(carb_g),
                "fat_g": float(fat_g),
            },
            "portion_g": portion_g,
            "portion_label": portion_label,
            "aliases": tuple(aliases),
            "flags": tuple(flags),
        }
        index[name] = entry
        for alias in aliases:
            index.setdefault(alias, entry)
    return index


MANUAL_FOOD_INDEX = _build_manual_index()
_remote_food_cache: dict[str, dict | None] = {}


def _normalize_food_query(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).strip().lower()


def match_manual_food(query: str) -> dict | None:
    """先精确匹配名称/别名，再做包含匹配。"""
    normalized = _normalize_food_query(query)
    if not normalized:
        return None
    if normalized in MANUAL_FOOD_INDEX:
        return MANUAL_FOOD_INDEX[normalized]

    best = None
    best_score = 0
    for entry in MANUAL_FOOD_INDEX.values():
        for key in (entry["name"], *entry["aliases"]):
            normalized_key = _normalize_food_query(key)
            if len(normalized_key) < 2:
                continue
            # 避免“宿舍自制豆腐锅”因为含“豆腐”就被当成 150g 豆腐：
            # 只接受长度接近的包含匹配（最多多/少两个字）。
            if (
                normalized_key in normalized
                and len(normalized) <= len(normalized_key) + 2
            ):
                score = 50 + len(normalized_key)
            elif (
                normalized in normalized_key
                and len(normalized_key) <= len(normalized) + 2
            ):
                score = 40 + len(normalized)
            else:
                continue
            if score > best_score:
                best_score = score
                best = entry
    return best


def _online_name_matches(query: str, product_name: str) -> bool:
    """避免 Open Food Facts 把无关的英文商品当成中文菜名返回。"""
    normalized_query = _normalize_food_query(query)
    normalized_name = _normalize_food_query(product_name)
    if not normalized_query or not normalized_name:
        return False
    if normalized_query in normalized_name or normalized_name in normalized_query:
        return True
    query_tokens = set(re.findall(r"[a-z0-9]+", normalized_query))
    name_tokens = set(re.findall(r"[a-z0-9]+", normalized_name))
    return bool(query_tokens & name_tokens)


def fetch_online_food(query: str) -> dict | None:
    """从 Open Food Facts 查包装食品/零食的每 100g 营养；失败返回 None。"""
    normalized = str(query or "").strip()
    if not normalized:
        return None
    cache_key = normalized.lower()
    if cache_key in _remote_food_cache:
        return _remote_food_cache[cache_key]

    result = None
    is_barcode = bool(re.fullmatch(r"\d{8,14}", normalized))
    # Open Food Facts 的中文检索质量很差，常把英文奶酪当成“豆腐锅”。
    # 中文菜名直接交给本地库/DeepSeek；条形码仍然照常查。
    if not is_barcode and re.search(r"[一-鿿]", normalized):
        _remote_food_cache[cache_key] = None
        return None
    try:
        if is_barcode:
            url = (
                "https://world.openfoodfacts.org/api/v2/product/"
                f"{normalized}.json?fields=product_name,nutriments,serving_size"
            )
        else:
            params = urllib.parse.urlencode(
                {
                    "search_terms": normalized,
                    "page_size": 5,
                    "fields": "product_name,nutriments,serving_size",
                }
            )
            url = "https://world.openfoodfacts.org/api/v2/search?" + params
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "doulv-fat-loss-buddy/1.0 (local personal app)",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=4) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))

        products = (
            [payload.get("product") or {}]
            if is_barcode
            else payload.get("products", [])
        )
        for product in products:
            nutriments = product.get("nutriments") or {}
            kcal = nutriments.get("energy-kcal_100g")
            if kcal is None and nutriments.get("energy_100g") is not None:
                try:
                    kcal = float(nutriments["energy_100g"]) / 4.184
                except (TypeError, ValueError):
                    kcal = None
            protein = nutriments.get("proteins_100g")
            carb = nutriments.get("carbohydrates_100g")
            fat = nutriments.get("fat_100g")
            if kcal is None or protein is None or carb is None or fat is None:
                continue
            try:
                kcal = float(kcal)
                protein = float(protein)
                carb = float(carb)
                fat = float(fat)
            except (TypeError, ValueError):
                continue
            if kcal <= 0 or kcal > 1000:
                continue
            name = str(
                product.get("product_name")
                or (f"条码 {normalized}" if is_barcode else normalized)
            ).strip()[:60]
            if not is_barcode and not _online_name_matches(normalized, name):
                continue
            result = {
                "name": name,
                "category": "包装食品",
                "per_100g": {
                    "kcal": round(kcal, 1),
                    "protein_g": round(protein, 1),
                    "carb_g": round(carb, 1),
                    "fat_g": round(fat, 1),
                },
                "portion_g": 100,
                "portion_label": "100 克",
                "aliases": (),
                "flags": (),
                "online": True,
            }
            break
    except Exception as exc:  # noqa: BLE001 - 网络查询失败不应该阻断本地估算
        print(f"  [在线食物查询失败] {normalized}: {type(exc).__name__}: {exc}")

    _remote_food_cache[cache_key] = result
    return result


COOKABLE_CATEGORIES = {"主食", "肉类", "蛋类", "水产", "豆制品", "蔬菜", "家常菜"}
COOKING_METHODS = {
    "original": ("按原菜品", 0.0, 0.0, 0.0, 0.0, "按食物库的常见做法估算。"),
    "boil": ("水煮/清蒸", 0.0, 0.0, 0.0, 0.0, "不额外加油；如果实际加了油，选少油煎/炒。"),
    "pan": ("少油煎/炒", 60.0, 0.0, 0.0, 6.5, "按每 100g 约加 6-7g 油估算。"),
    "air": ("空气炸/烤", 35.0, 0.0, 0.0, 3.8, "按每 100g 约加 4g 油/腌料估算。"),
    "braise": ("红烧/重油", 110.0, 0.0, 2.0, 11.0, "按每 100g 约加 11g 油和少量糖估算。"),
    "deep": ("油炸", 220.0, 0.0, 8.0, 22.0, "按每 100g 约吸油 20g 以上估算。"),
}


def apply_cooking_method(per_100g: dict, category: str, method: str | None):
    key = method if method in COOKING_METHODS else "original"
    if category not in COOKABLE_CATEGORIES:
        key = "original"
    label, kcal_add, protein_add, carb_add, fat_add, note = COOKING_METHODS[key]
    adjusted = {
        "kcal": round(float(per_100g["kcal"]) + kcal_add, 1),
        "protein_g": round(float(per_100g["protein_g"]) + protein_add, 1),
        "carb_g": round(float(per_100g["carb_g"]) + carb_add, 1),
        "fat_g": round(float(per_100g["fat_g"]) + fat_add, 1),
    }
    return adjusted, key, label, note


def build_food_feedback(per_100g: dict, flags, category: str) -> dict:
    """根据每 100g 营养和品类给出简短的优劣提示。"""
    kcal = float(per_100g.get("kcal") or 0)
    protein = float(per_100g.get("protein_g") or 0)
    carb = float(per_100g.get("carb_g") or 0)
    fat = float(per_100g.get("fat_g") or 0)
    flag_set = set(flags or ())
    protein_ratio = (protein * 4 / kcal) if kcal > 0 else 0
    fat_ratio = (fat * 9 / kcal) if kcal > 0 else 0

    pros = []
    cons = []
    if protein >= 12 or protein_ratio >= 0.22:
        pros.append("蛋白质较充足，有助于饱腹和保住肌肉")
    if "veg" in flag_set:
        pros.append("提供蔬菜/水果，膳食纤维更友好")
    if "whole_grain" in flag_set:
        pros.append("粗粮/全谷物，饱腹感更持久")
    if "calcium" in flag_set:
        pros.append("有助于补充钙")
    if (
        0 < kcal <= 120
        and "sugar" not in flag_set
        and "fried" not in flag_set
    ):
        pros.append("能量密度较低，适合控制总量")

    carb_ratio = (carb * 4 / kcal) if kcal > 0 else 0
    if "fried" in flag_set or (fat >= 15 and fat_ratio >= 0.4):
        cons.append("脂肪偏高，注意烹饪用油和份量")
    if "sugar" in flag_set:
        cons.append("糖偏高，容易带来额外热量")
    if (
        "whole_grain" not in flag_set
        and "sugar" not in flag_set
        and category in {"主食", "快餐"}
        and (carb >= 45 or carb_ratio >= 0.6)
    ):
        cons.append("精制碳水偏高，建议搭配蛋白质和蔬菜")
    if "sodium" in flag_set:
        cons.append("钠偏高，下一餐少盐、多喝水")
    if kcal >= 300:
        cons.append("能量密度较高，先控制份量")
    if protein < 5 and kcal > 150:
        cons.append("蛋白质偏少，建议搭配鸡蛋/牛奶/豆制品")
    if category in {"快餐", "零食", "甜品"} and not cons:
        cons.append("属于高热量品类，偶尔吃可以，别当日常主食")

    if not pros:
        pros.append("可以作为当天饮食的一部分，关键是控制份量")
    if not cons:
        cons.append("没有明显短板，注意整体搭配和份量")

    return {"pros": pros, "cons": cons}


def build_food_lookup(
    query: str,
    quantity_g: float,
    cooking_method: str | None = "original",
) -> dict:
    """按食物名和克数返回营养估算；本地库优先，其次在线查询。"""
    query = str(query or "").strip()
    if not query:
        return {"status": "error", "message": "食物名称不能为空"}

    try:
        quantity = float(quantity_g)
    except (TypeError, ValueError):
        return {"status": "error", "message": "份量必须是数字"}
    if not 1 <= quantity <= 3000:
        return {"status": "error", "message": "份量需在 1-3000 克之间"}

    entry = match_manual_food(query)
    source = "local"
    if entry is None:
        entry = fetch_online_food(query)
        source = "openfoodfacts"

    if entry is None:
        return {
            "status": "ok",
            "found": False,
            "needs_manual": True,
            "query": query,
            "quantity_g": round(quantity, 1),
            "message": "本地食物库和网上都没有查到，可以手动填写每 100g 的热量与三大营养素。",
        }

    base_per_100g = entry["per_100g"]
    per_100g, method_key, method_label, method_note = apply_cooking_method(
        base_per_100g, entry["category"], cooking_method
    )
    factor = quantity / 100.0
    total = {
        "kcal": int(round(float(per_100g["kcal"]) * factor)),
        "protein_g": round(float(per_100g["protein_g"]) * factor, 1),
        "carb_g": round(float(per_100g["carb_g"]) * factor, 1),
        "fat_g": round(float(per_100g["fat_g"]) * factor, 1),
    }
    feedback = build_food_feedback(per_100g, entry.get("flags", ()), entry["category"])
    note = (
        "数据来自 Open Food Facts，按每 100g 换算，实际以包装标签为准。"
        if source == "openfoodfacts"
        else "按常见食物成分估算，实际热量受做法和份量影响，仅供参考。"
    )
    if method_key != "original":
        note = f"已按「{method_label}」调整：{method_note}"
    return {
        "status": "ok",
        "found": True,
        "query": query,
        "source": source,
        "food": {
            "name": entry["name"],
            "category": entry["category"],
            "per_100g": per_100g,
            "base_per_100g": base_per_100g,
            "portion_g": entry.get("portion_g"),
            "portion_label": entry.get("portion_label"),
        },
        "cooking": {
            "method": method_key,
            "label": method_label,
            "note": method_note,
        },
        "quantity_g": round(quantity, 1),
        "total": total,
        "pros": feedback["pros"],
        "cons": feedback["cons"],
        "note": note,
    }


def _derive_meal_levels(total: dict, entry: dict | None) -> tuple[int, int, int]:
    """根据营养和食物标记推导蛋白质/钠/蔬菜等级，供今日汇总使用。"""
    kcal = float(total.get("kcal") or 0)
    protein = float(total.get("protein_g") or 0)
    protein_ratio = (protein * 4 / kcal) if kcal > 0 else 0
    if protein >= 20 or protein_ratio >= 0.25:
        protein_level = 2
    elif protein >= 10 or protein_ratio >= 0.15:
        protein_level = 1
    else:
        protein_level = 0

    flags = set((entry or {}).get("flags", ()))
    category = (entry or {}).get("category", "")
    sodium_level = 2 if "sodium" in flags else (1 if category == "快餐" else 0)
    veg_level = 1 if ("veg" in flags or category in {"蔬菜", "水果"}) else 0
    return protein_level, sodium_level, veg_level


# 宿舍做饭条件：只影响宿舍餐推荐，不影响普通记录。
DORM_REGIONS = {
    "全国": 0.9,
    "一线城市": 1.32,
    "新一线城市": 1.08,
    "二线城市": 0.96,
    "三线城市": 0.86,
    "四线及以下": 0.78,
    "县城/乡镇": 0.72,
    "学校郊区/乡镇": 0.74,
    "其他地区": 0.88,
    "北京": 1.38,
    "上海": 1.4,
    "广州": 1.26,
    "深圳": 1.33,
    "杭州": 1.2,
    "南京": 1.16,
    "苏州": 1.18,
    "宁波": 1.14,
    "无锡": 1.1,
    "温州": 1.06,
    "金华": 1.02,
    "天津": 1.12,
    "石家庄": 0.94,
    "太原": 0.92,
    "呼和浩特": 0.94,
    "唐山": 0.92,
    "沈阳": 0.88,
    "大连": 1.08,
    "长春": 0.9,
    "哈尔滨": 0.9,
    "成都": 1.02,
    "重庆": 1.0,
    "武汉": 1.04,
    "长沙": 1.0,
    "郑州": 0.96,
    "洛阳": 0.92,
    "西安": 0.96,
    "兰州": 0.86,
    "西宁": 0.9,
    "银川": 0.88,
    "乌鲁木齐": 0.95,
    "合肥": 1.0,
    "福州": 1.08,
    "厦门": 1.16,
    "南昌": 0.94,
    "济南": 1.0,
    "青岛": 1.08,
    "南宁": 0.98,
    "海口": 1.1,
    "贵阳": 0.94,
    "昆明": 0.96,
    "拉萨": 1.05,
    "珠海": 1.18,
    "佛山": 1.08,
    "东莞": 1.08,
    "惠州": 0.98,
    "泉州": 1.0,
    "烟台": 0.98,
    "徐州": 0.94,
    "香港": 1.55,
    "澳门": 1.5,
}

DORM_COOKING_TOOLS = {"air_fryer", "electric_pot", "microwave"}

DORM_APPLIANCES = {
    "fridge": "冰箱",
    "air_fryer": "空气炸锅",
    "electric_pot": "电煮锅/电饭煲",
    "microwave": "微波炉",
    "knife_board": "刀具砧板",
}

DORM_RECIPES = [
    {
        "id": "oat-yogurt",
        "name": "酸奶燕麦杯",
        "tags": ["免开火", "免工具", "高蛋白"],
        "cost_yuan": 8,
        "kcal": 320,
        "protein_g": 18,
        "carb_g": 45,
        "fat_g": 8,
        "time_min": 5,
        "tools": [],
        "steps": ["无糖酸奶倒入杯中", "加入即食燕麦和一小把水果", "拌匀静置 5 分钟即可"],
        "storage": "现做现吃；有冰箱可冷藏 1 天，无冰箱不建议过夜。",
    },
    {
        "id": "chicken-bread",
        "name": "即食鸡胸 + 全麦面包",
        "tags": ["免开火", "高蛋白"],
        "cost_yuan": 12,
        "kcal": 350,
        "protein_g": 30,
        "carb_g": 35,
        "fat_g": 8,
        "time_min": 3,
        "tools": [],
        "steps": ["即食鸡胸撕成条", "夹进全麦面包，加一片生菜或番茄", "可以加一点黑胡椒"],
        "storage": "即食鸡胸开封后当天吃完；无冰箱不要存放开封熟食。",
    },
    {
        "id": "tuna-corn-salad",
        "name": "金枪鱼玉米沙拉",
        "tags": ["免开火", "免工具", "高蛋白"],
        "cost_yuan": 13,
        "kcal": 300,
        "protein_g": 22,
        "carb_g": 28,
        "fat_g": 10,
        "time_min": 8,
        "tools": [],
        "steps": ["金枪鱼罐头沥水", "和即食玉米粒、生菜拌匀", "用一点酸奶或黑胡椒代替沙拉酱"],
        "storage": "现做现吃；有冰箱可冷藏半天。",
    },
    {
        "id": "milk-banana-oats",
        "name": "牛奶香蕉燕麦",
        "tags": ["免开火", "免工具"],
        "cost_yuan": 8,
        "kcal": 380,
        "protein_g": 16,
        "carb_g": 60,
        "fat_g": 9,
        "time_min": 3,
        "tools": [],
        "steps": ["即食燕麦倒进碗里", "加牛奶或奶粉冲的牛奶", "香蕉切片铺上，静置 5 分钟"],
        "storage": "现做现吃；无冰箱时用常温奶或奶粉。",
    },
    {
        "id": "convenience-combo",
        "name": "便利店减脂组合",
        "tags": ["免开火", "免工具"],
        "cost_yuan": 10,
        "kcal": 330,
        "protein_g": 18,
        "carb_g": 40,
        "fat_g": 9,
        "time_min": 0,
        "tools": [],
        "steps": ["无糖豆浆或纯牛奶", "一个茶叶蛋", "一根玉米或一个饭团，先吃蛋和豆浆"],
        "storage": "现买现吃；不要买需要冷藏却在常温货架的熟食。",
    },
    {
        "id": "cold-tofu",
        "name": "凉拌嫩豆腐",
        "tags": ["免开火", "免工具", "高蛋白"],
        "cost_yuan": 6,
        "kcal": 180,
        "protein_g": 16,
        "carb_g": 8,
        "fat_g": 10,
        "time_min": 5,
        "tools": [],
        "steps": ["盒装嫩豆腐倒进碗里", "加一点生抽、醋和葱花", "想更香可以加几滴香油"],
        "storage": "开封后当天吃完；无冰箱不要留到下一餐。",
    },
    {
        "id": "yogurt-fruit-nuts",
        "name": "酸奶水果坚果杯",
        "tags": ["免开火", "免工具"],
        "cost_yuan": 10,
        "kcal": 280,
        "protein_g": 10,
        "carb_g": 30,
        "fat_g": 12,
        "time_min": 5,
        "tools": [],
        "steps": ["无糖酸奶打底", "铺上当季水果", "撒一小把坚果，别超过 10 颗"],
        "storage": "现做现吃；无冰箱时用常温酸奶。",
    },
    {
        "id": "overnight-oats",
        "name": "隔夜燕麦杯",
        "tags": ["免开火", "需要冰箱"],
        "cost_yuan": 7,
        "kcal": 340,
        "protein_g": 18,
        "carb_g": 50,
        "fat_g": 8,
        "time_min": 5,
        "tools": ["fridge"],
        "steps": ["燕麦、牛奶/酸奶、奇亚籽装进密封杯", "搅匀后冷藏一夜", "第二天加水果直接吃"],
        "storage": "冷藏 1-2 天；无冰箱不做这道。",
    },
    {
        "id": "chicken-salad",
        "name": "鸡胸生菜沙拉碗",
        "tags": ["需要冰箱", "高蛋白"],
        "cost_yuan": 15,
        "kcal": 350,
        "protein_g": 35,
        "carb_g": 20,
        "fat_g": 12,
        "time_min": 15,
        "tools": ["fridge", "knife_board"],
        "steps": ["即食鸡胸或提前煮好的鸡胸撕条", "生菜、番茄、黄瓜洗净切好", "用酸奶+黑胡椒拌匀"],
        "storage": "冷藏 1 天；生菜洗净后要沥干再冷藏。",
    },
    {
        "id": "sandwich",
        "name": "鸡蛋生菜三明治",
        "tags": ["需要冰箱"],
        "cost_yuan": 10,
        "kcal": 380,
        "protein_g": 22,
        "carb_g": 40,
        "fat_g": 12,
        "time_min": 10,
        "tools": ["fridge", "knife_board"],
        "steps": ["煮鸡蛋或煎蛋", "全麦面包夹生菜、番茄和蛋", "用保鲜膜压紧再切半"],
        "storage": "冷藏 1 天；无冰箱现做现吃。",
    },
    {
        "id": "tomato-egg-noodles",
        "name": "番茄鸡蛋面",
        "tags": ["电煮锅", "热食"],
        "cost_yuan": 10,
        "kcal": 450,
        "protein_g": 22,
        "carb_g": 60,
        "fat_g": 12,
        "time_min": 15,
        "tools": ["electric_pot", "knife_board"],
        "steps": ["番茄切块，鸡蛋打散", "锅里少油炒蛋盛出，再炒番茄出汁", "加水下面条，最后把蛋倒回去"],
        "storage": "现做现吃；有冰箱可冷藏 1 天，复热要彻底。",
    },
    {
        "id": "chicken-veggie-noodles",
        "name": "青菜鸡胸面",
        "tags": ["电煮锅", "高蛋白"],
        "cost_yuan": 13,
        "kcal": 430,
        "protein_g": 32,
        "carb_g": 50,
        "fat_g": 9,
        "time_min": 18,
        "tools": ["electric_pot", "knife_board"],
        "steps": ["鸡胸切薄片，用生抽和黑胡椒腌 5 分钟", "水开下面条和鸡胸", "最后放青菜，煮熟即可"],
        "storage": "现做现吃；有冰箱可冷藏 1 天。",
    },
    {
        "id": "boiled-chicken-veg",
        "name": "水煮鸡胸 + 青菜",
        "tags": ["电煮锅", "高蛋白", "低油"],
        "cost_yuan": 12,
        "kcal": 330,
        "protein_g": 35,
        "carb_g": 20,
        "fat_g": 8,
        "time_min": 15,
        "tools": ["electric_pot"],
        "steps": ["水开下鸡胸煮熟，撕成条", "同一锅水焯青菜", "加生抽、醋、黑胡椒拌匀"],
        "storage": "冷藏 1 天；无冰箱现做现吃。",
    },
    {
        "id": "sweet-potato-egg",
        "name": "紫薯 + 水煮蛋",
        "tags": ["电煮锅", "免开火主食"],
        "cost_yuan": 7,
        "kcal": 300,
        "protein_g": 18,
        "carb_g": 40,
        "fat_g": 6,
        "time_min": 20,
        "tools": ["electric_pot"],
        "steps": ["紫薯洗净切块", "和鸡蛋一起下锅煮 15 分钟", "捞出即可，紫薯可以带皮吃"],
        "storage": "紫薯常温阴凉 2-3 天；煮熟的蛋冷藏 1 天。",
    },
    {
        "id": "oat-milk-porridge",
        "name": "牛奶燕麦粥",
        "tags": ["电煮锅", "热食"],
        "cost_yuan": 6,
        "kcal": 300,
        "protein_g": 15,
        "carb_g": 45,
        "fat_g": 7,
        "time_min": 8,
        "tools": ["electric_pot"],
        "steps": ["燕麦加水煮 3 分钟", "倒入牛奶或奶粉，小火搅匀", "关火后加香蕉或蓝莓"],
        "storage": "现煮现吃；冷藏不超过 1 天。",
    },
    {
        "id": "tofu-corn-soup",
        "name": "豆腐玉米汤",
        "tags": ["电煮锅", "低油"],
        "cost_yuan": 8,
        "kcal": 280,
        "protein_g": 16,
        "carb_g": 35,
        "fat_g": 7,
        "time_min": 15,
        "tools": ["electric_pot", "knife_board"],
        "steps": ["豆腐切块，玉米切段", "水开下玉米煮 8 分钟", "放豆腐和青菜再煮 3 分钟，少盐"],
        "storage": "冷藏 1 天；无冰箱当天吃完。",
    },
    {
        "id": "airfryer-chicken",
        "name": "空气炸鸡胸",
        "tags": ["空气炸锅", "高蛋白"],
        "cost_yuan": 13,
        "kcal": 300,
        "protein_g": 38,
        "carb_g": 5,
        "fat_g": 12,
        "time_min": 20,
        "tools": ["air_fryer"],
        "steps": ["鸡胸切厚片，用生抽、黑胡椒、蒜粉腌 10 分钟", "空气炸锅 190℃ 烤 12-15 分钟", "中途翻面一次"],
        "storage": "现做现吃；冷藏 1 天，复热要彻底。",
    },
    {
        "id": "airfryer-veg",
        "name": "空气炸蔬菜拼盘",
        "tags": ["空气炸锅", "低油"],
        "cost_yuan": 7,
        "kcal": 200,
        "protein_g": 6,
        "carb_g": 25,
        "fat_g": 8,
        "time_min": 18,
        "tools": ["air_fryer", "knife_board"],
        "steps": ["西兰花、胡萝卜、土豆切块", "拌一点点油和盐", "200℃ 烤 15 分钟，中途翻面"],
        "storage": "现做现吃；冷藏 1 天。",
    },
    {
        "id": "airfryer-sweetpotato",
        "name": "烤红薯",
        "tags": ["空气炸锅", "免开火主食"],
        "cost_yuan": 4,
        "kcal": 220,
        "protein_g": 4,
        "carb_g": 50,
        "fat_g": 1,
        "time_min": 25,
        "tools": ["air_fryer"],
        "steps": ["红薯洗净擦干", "200℃ 烤 20-25 分钟", "筷子能轻松扎透即可"],
        "storage": "常温阴凉 2-3 天；烤熟后冷藏 2 天。",
    },
    {
        "id": "airfryer-tofu",
        "name": "空气炸豆腐",
        "tags": ["空气炸锅", "高蛋白"],
        "cost_yuan": 6,
        "kcal": 240,
        "protein_g": 18,
        "carb_g": 12,
        "fat_g": 13,
        "time_min": 15,
        "tools": ["air_fryer"],
        "steps": ["老豆腐切块，用厨房纸吸干水", "200℃ 烤 12 分钟", "出锅蘸一点生抽和醋"],
        "storage": "现做现吃；冷藏 1 天。",
    },
    {
        "id": "microwave-egg",
        "name": "微波炉蒸蛋",
        "tags": ["微波炉", "高蛋白"],
        "cost_yuan": 4,
        "kcal": 180,
        "protein_g": 14,
        "carb_g": 5,
        "fat_g": 11,
        "time_min": 8,
        "tools": ["microwave"],
        "steps": ["鸡蛋打散，加 1.5 倍温水", "撇去泡沫，盖一个盘子", "中火 3-4 分钟，关火焖 1 分钟"],
        "storage": "现做现吃；不要反复加热。",
    },
    {
        "id": "microwave-oats",
        "name": "微波炉燕麦杯",
        "tags": ["微波炉", "免开火主食"],
        "cost_yuan": 5,
        "kcal": 300,
        "protein_g": 12,
        "carb_g": 50,
        "fat_g": 6,
        "time_min": 5,
        "tools": ["microwave"],
        "steps": ["燕麦和牛奶放进微波炉碗", "高火 2 分钟", "取出搅匀，加水果"],
        "storage": "现做现吃；冷藏 1 天。",
    },
    {
        "id": "microwave-chicken-veg",
        "name": "微波鸡胸蔬菜",
        "tags": ["微波炉", "需要冰箱", "高蛋白"],
        "cost_yuan": 12,
        "kcal": 320,
        "protein_g": 32,
        "carb_g": 18,
        "fat_g": 10,
        "time_min": 10,
        "tools": ["microwave", "fridge"],
        "steps": ["鸡胸切薄片腌 5 分钟", "和蔬菜放进微波炉碗，加一点水", "盖盖子高火 4-5 分钟，确认熟透"],
        "storage": "需要冰箱保存生鸡胸；熟后冷藏 1 天。",
    },
    # ---- 中式养生 ----
    {
        "id": "yam-millet-porridge",
        "name": "山药小米粥",
        "cuisine": "chinese",
        "tags": ["电煮锅", "养生", "低油"],
        "cost_yuan": 5,
        "kcal": 260,
        "protein_g": 9,
        "carb_g": 48,
        "fat_g": 4,
        "time_min": 25,
        "tools": ["electric_pot"],
        "steps": ["小米洗净，山药去皮切小块", "加水煮开后转小火 20 分钟", "关火焖 5 分钟，不加糖"],
        "storage_fridge": "冷藏 1 天，复热要彻底。",
        "storage_no_fridge": "现煮现吃，无冰箱不留到下一餐。",
        "storage": "冷藏 1 天；无冰箱现煮现吃。",
    },
    {
        "id": "wintermelon-shrimp-soup",
        "name": "冬瓜虾皮汤",
        "cuisine": "chinese",
        "tags": ["电煮锅", "养生", "低卡"],
        "cost_yuan": 6,
        "kcal": 120,
        "protein_g": 10,
        "carb_g": 8,
        "fat_g": 5,
        "time_min": 15,
        "tools": ["electric_pot"],
        "steps": ["冬瓜去皮切薄片", "水开下冬瓜和一小把虾皮", "煮 8 分钟，少盐出锅"],
        "storage_fridge": "冷藏 1 天，复热彻底。",
        "storage_no_fridge": "现煮现吃，无冰箱当天吃完。",
        "storage": "冷藏 1 天；无冰箱当天吃完。",
    },
    {
        "id": "tomato-tofu-soup",
        "name": "番茄豆腐汤",
        "cuisine": "chinese",
        "tags": ["电煮锅", "养生", "高蛋白"],
        "cost_yuan": 6,
        "kcal": 180,
        "protein_g": 14,
        "carb_g": 12,
        "fat_g": 8,
        "time_min": 15,
        "tools": ["electric_pot", "knife_board"],
        "steps": ["番茄切块，豆腐切小块", "番茄先煮出汁，再下豆腐", "煮 5 分钟，少盐"],
        "storage_fridge": "冷藏 1 天。",
        "storage_no_fridge": "现煮现吃，无冰箱当天吃完。",
        "storage": "冷藏 1 天；无冰箱当天吃完。",
    },
    {
        "id": "mushroom-greens",
        "name": "香菇青菜",
        "cuisine": "chinese",
        "tags": ["电煮锅", "养生", "低卡"],
        "cost_yuan": 5,
        "kcal": 130,
        "protein_g": 6,
        "carb_g": 12,
        "fat_g": 7,
        "time_min": 12,
        "tools": ["electric_pot", "knife_board"],
        "steps": ["香菇切片，青菜洗净", "少油炒香香菇", "下青菜翻炒，少盐出锅"],
        "storage_fridge": "冷藏 1 天。",
        "storage_no_fridge": "当餐吃完。",
        "storage": "冷藏 1 天；无冰箱当餐吃完。",
    },
    {
        "id": "pumpkin-millet-porridge",
        "name": "南瓜小米粥",
        "cuisine": "chinese",
        "tags": ["电煮锅", "养生", "低油"],
        "cost_yuan": 4,
        "kcal": 220,
        "protein_g": 7,
        "carb_g": 45,
        "fat_g": 2,
        "time_min": 20,
        "tools": ["electric_pot"],
        "steps": ["南瓜去皮切小块", "和小米一起加水煮开", "转小火 15 分钟，不加糖"],
        "storage_fridge": "冷藏 1 天。",
        "storage_no_fridge": "现煮现吃。",
        "storage": "冷藏 1 天；无冰箱现煮现吃。",
    },
    {
        "id": "goji-steamed-egg",
        "name": "枸杞蒸蛋",
        "cuisine": "chinese",
        "tags": ["微波炉", "养生", "高蛋白"],
        "cost_yuan": 4,
        "kcal": 190,
        "protein_g": 15,
        "carb_g": 5,
        "fat_g": 12,
        "time_min": 8,
        "tools": ["microwave"],
        "steps": ["鸡蛋打散，加 1.5 倍温水", "撒几颗枸杞，盖盘子", "中火 3 分钟，焖 1 分钟"],
        "storage_fridge": "现做现吃，不建议反复加热。",
        "storage_no_fridge": "现做现吃。",
        "storage": "现做现吃。",
    },
    {
        "id": "black-rice-oat-porridge",
        "name": "黑米燕麦粥",
        "cuisine": "chinese",
        "tags": ["电煮锅", "养生", "高纤维"],
        "cost_yuan": 5,
        "kcal": 260,
        "protein_g": 10,
        "carb_g": 48,
        "fat_g": 4,
        "time_min": 20,
        "tools": ["electric_pot"],
        "steps": ["黑米提前泡 30 分钟", "加水煮 15 分钟", "加燕麦再煮 3 分钟"],
        "storage_fridge": "冷藏 1 天。",
        "storage_no_fridge": "现煮现吃。",
        "storage": "冷藏 1 天；无冰箱现煮现吃。",
    },
    {
        "id": "wood-ear-salad",
        "name": "凉拌木耳",
        "cuisine": "chinese",
        "tags": ["电煮锅", "养生", "低卡"],
        "cost_yuan": 5,
        "kcal": 90,
        "protein_g": 4,
        "carb_g": 10,
        "fat_g": 4,
        "time_min": 10,
        "tools": ["electric_pot", "knife_board"],
        "steps": ["干木耳泡发洗净", "水开焯 2 分钟，捞出过凉水", "加醋、生抽、蒜末拌匀"],
        "storage_fridge": "冷藏 1 天，吃前确认没有异味。",
        "storage_no_fridge": "当餐吃完，泡发木耳不要常温过夜。",
        "storage": "冷藏 1 天；无冰箱当餐吃完。",
    },
    # ---- 西式 ----
    {
        "id": "tuna-sandwich",
        "name": "金枪鱼全麦三明治",
        "cuisine": "western",
        "tags": ["免开火", "高蛋白"],
        "cost_yuan": 12,
        "kcal": 330,
        "protein_g": 24,
        "carb_g": 35,
        "fat_g": 10,
        "time_min": 5,
        "tools": [],
        "steps": ["金枪鱼罐头沥水", "和酸奶/黑胡椒拌成馅", "夹进全麦面包，加生菜"],
        "storage_fridge": "冷藏 1 天。",
        "storage_no_fridge": "现做现吃。",
        "storage": "冷藏 1 天；无冰箱现做现吃。",
    },
    {
        "id": "greek-yogurt-berry",
        "name": "希腊酸奶莓果碗",
        "cuisine": "western",
        "tags": ["需要冰箱", "高蛋白"],
        "cost_yuan": 10,
        "kcal": 240,
        "protein_g": 18,
        "carb_g": 25,
        "fat_g": 7,
        "time_min": 5,
        "tools": ["fridge"],
        "steps": ["希腊酸奶倒进碗里", "铺上莓果或当季水果", "撒一小把燕麦"],
        "storage_fridge": "冷藏 1 天。",
        "storage_no_fridge": "无冰箱不做这道。",
        "storage": "冷藏 1 天；无冰箱不做。",
    },
    {
        "id": "tuna-tomato-pasta",
        "name": "番茄金枪鱼意面",
        "cuisine": "western",
        "tags": ["电煮锅", "高蛋白"],
        "cost_yuan": 14,
        "kcal": 420,
        "protein_g": 28,
        "carb_g": 55,
        "fat_g": 9,
        "time_min": 18,
        "tools": ["electric_pot"],
        "steps": ["意面煮 8-10 分钟", "番茄炒出汁，加金枪鱼", "把面和酱拌匀，少盐"],
        "storage_fridge": "冷藏 1 天，复热彻底。",
        "storage_no_fridge": "现做现吃。",
        "storage": "冷藏 1 天；无冰箱现做现吃。",
    },
    {
        "id": "airfryer-chicken-veg",
        "name": "空气炸鸡胸蔬菜",
        "cuisine": "western",
        "tags": ["空气炸锅", "高蛋白"],
        "cost_yuan": 14,
        "kcal": 330,
        "protein_g": 36,
        "carb_g": 15,
        "fat_g": 13,
        "time_min": 20,
        "tools": ["air_fryer", "knife_board"],
        "steps": ["鸡胸和蔬菜切块，拌黑胡椒", "190℃ 烤 15 分钟", "中途翻面一次"],
        "storage_fridge": "生鸡胸冷藏 1-2 天；熟后冷藏 1 天。",
        "storage_no_fridge": "生鸡胸当天做，熟后当餐吃完。",
        "storage": "生鸡胸冷藏 1-2 天；熟后冷藏 1 天。",
    },
    {
        "id": "avocado-egg-toast",
        "name": "牛油果鸡蛋吐司",
        "cuisine": "western",
        "tags": ["免开火", "高蛋白"],
        "cost_yuan": 13,
        "kcal": 380,
        "protein_g": 18,
        "carb_g": 30,
        "fat_g": 20,
        "time_min": 8,
        "tools": ["knife_board"],
        "steps": ["鸡蛋煮熟切片", "牛油果压泥，抹在全麦面包上", "铺鸡蛋，撒黑胡椒"],
        "storage_fridge": "冷藏 1 天；牛油果易氧化。",
        "storage_no_fridge": "现做现吃。",
        "storage": "冷藏 1 天；无冰箱现做现吃。",
    },
    {
        "id": "microwave-protein-oats",
        "name": "微波蛋白燕麦杯",
        "cuisine": "western",
        "tags": ["微波炉", "高蛋白"],
        "cost_yuan": 6,
        "kcal": 300,
        "protein_g": 20,
        "carb_g": 35,
        "fat_g": 8,
        "time_min": 6,
        "tools": ["microwave"],
        "steps": ["燕麦、牛奶、蛋白粉放进碗里", "高火 2 分钟", "取出搅匀，加香蕉片"],
        "storage_fridge": "冷藏 1 天。",
        "storage_no_fridge": "现做现吃。",
        "storage": "冷藏 1 天；无冰箱现做现吃。",
    },
]

DORM_RECIPE_STORAGE = {
    "oat-yogurt": ("密封冷藏 1 天。", "现做现吃，不加奶/酸奶过夜。"),
    "chicken-bread": ("即食鸡胸开封后冷藏 1 天。", "开封当天吃完，不放常温过夜。"),
    "tuna-corn-salad": ("冷藏半天。", "现做现吃，不留到下一餐。"),
    "milk-banana-oats": ("冷藏 1 天。", "用常温奶或奶粉，现做现吃。"),
    "convenience-combo": ("熟食冷藏 1 天。", "现买现吃，茶叶蛋/豆浆当天吃完。"),
    "cold-tofu": ("开封后冷藏 1 天。", "开封当天吃完。"),
    "yogurt-fruit-nuts": ("冷藏 1 天。", "用常温酸奶，现做现吃。"),
    "overnight-oats": ("冷藏 1-2 天。", "无冰箱不做这道。"),
    "chicken-salad": ("冷藏 1 天，生菜要沥干。", "现做现吃，生菜当天吃完。"),
    "sandwich": ("冷藏 1 天。", "现做现吃。"),
    "tomato-egg-noodles": ("冷藏 1 天，复热要彻底。", "现做现吃。"),
    "chicken-veggie-noodles": ("冷藏 1 天，复热要彻底。", "现做现吃。"),
    "boiled-chicken-veg": ("冷藏 1 天。", "现做现吃。"),
    "sweet-potato-egg": ("熟紫薯/蛋冷藏 1 天。", "紫薯阴凉 2-3 天；熟蛋当天吃完。"),
    "oat-milk-porridge": ("冷藏 1 天。", "现煮现吃。"),
    "tofu-corn-soup": ("冷藏 1 天。", "当天吃完。"),
    "airfryer-chicken": ("生鸡胸冷藏 1-2 天；熟后冷藏 1 天。", "生鸡胸当天做；熟后当餐吃完。"),
    "airfryer-veg": ("冷藏 1 天。", "当餐吃完。"),
    "airfryer-sweetpotato": ("熟红薯冷藏 2 天。", "生红薯阴凉 2-3 天；熟后当天吃。"),
    "airfryer-tofu": ("冷藏 1 天。", "当餐吃完。"),
    "microwave-egg": ("现做现吃。", "现做现吃。"),
    "microwave-oats": ("冷藏 1 天。", "现做现吃。"),
    "microwave-chicken-veg": ("生鸡胸冷藏 1-2 天；熟后冷藏 1 天。", "生鸡胸当天做；熟后当餐吃完。"),
}

DORM_WESTERN_IDS = {
    "oat-yogurt",
    "tuna-corn-salad",
    "milk-banana-oats",
    "yogurt-fruit-nuts",
    "overnight-oats",
    "chicken-salad",
    "sandwich",
    "tuna-sandwich",
    "greek-yogurt-berry",
    "tuna-tomato-pasta",
    "airfryer-chicken-veg",
    "avocado-egg-toast",
    "microwave-protein-oats",
}

for _recipe in DORM_RECIPES:
    _recipe.setdefault(
        "cuisine", "western" if _recipe["id"] in DORM_WESTERN_IDS else "chinese"
    )
    _fridge, _no_fridge = DORM_RECIPE_STORAGE.get(
        _recipe["id"],
        (_recipe.get("storage", "冷藏 1 天。"), _recipe.get("storage", "现做现吃。")),
    )
    _recipe.setdefault("storage_fridge", _fridge)
    _recipe.setdefault("storage_no_fridge", _no_fridge)

DORM_HOWTO = {
    "fridge": {
        "title": "冰箱",
        "tips": [
            "适合冷藏生鲜、熟食和切开的水果。",
            "生熟分开，熟食用密封盒放上层。",
            "生肉/海鲜冷藏不超过 1-2 天，吃前彻底加热。",
            "叶菜用厨房纸包住再装袋，能多放 1-2 天。",
        ],
    },
    "air_fryer": {
        "title": "空气炸锅",
        "tips": [
            "适合鸡胸、豆腐、红薯、蔬菜，190℃ 15-20 分钟。",
            "垫锡纸或烘焙纸，别超过内胆容量。",
            "鸡胸切薄一点更容易熟，中途翻面。",
            "宿舍限电时不要和其他大功率电器同时用。",
        ],
    },
    "electric_pot": {
        "title": "电煮锅/电饭煲",
        "tips": [
            "适合煮面、粥、汤、水煮菜。",
            "先加水再开火，不要干烧。",
            "煮面/粥时有人看着，防溢锅。",
            "生熟分开，肉类必须彻底煮熟。",
        ],
    },
    "microwave": {
        "title": "微波炉",
        "tips": [
            "适合蒸蛋、燕麦、加热熟食。",
            "不要放金属餐具或带金边的碗。",
            "盖一个微波炉专用盖，防止溅油。",
            "加热后搅匀再吃，避免外热内冷。",
        ],
    },
    "knife_board": {
        "title": "刀具砧板",
        "tips": [
            "适合切菜、处理鸡胸；生熟砧板要分开。",
            "用完及时清洗晾干。",
            "切完生肉再切水果前，先洗刀和板。",
            "宿舍空间小，砧板用完立起来通风。",
        ],
    },
    "no_fridge": {
        "title": "没有冰箱",
        "tips": [
            "一次只买 1-2 天的量，优先买耐放的根茎类、苹果、橙子。",
            "叶菜、熟食当天吃完；不要常温存放肉类和奶制品。",
            "用保温袋 + 冰袋短途存放，回家尽快吃掉。",
        ],
    },
    "no_tool": {
        "title": "免开火",
        "tips": [
            "优先即食鸡胸、酸奶、燕麦、全麦面包、便利店组合。",
            "看包装背面每份克数和热量，别只看“0 糖”。",
            "没有工具也能把蛋白质和蔬菜凑齐。",
        ],
    },
}

SEASONAL_FRUITS = {
    "spring": [
        {"name": "草莓", "price": "15-35 元/斤", "origin": "辽宁/山东/云南", "storage": "冷藏 2-3 天", "no_fridge": "阴凉通风，1 天内吃完"},
        {"name": "菠萝", "price": "5-8 元/斤", "origin": "广东/海南", "storage": "切开冷藏 2 天", "no_fridge": "整只阴凉 2-3 天，切开当天吃完"},
        {"name": "芒果", "price": "8-15 元/斤", "origin": "海南/广西", "storage": "熟后冷藏 2 天", "no_fridge": "熟后阴凉 1 天"},
    ],
    "summer": [
        {"name": "西瓜", "price": "1-3 元/斤", "origin": "山东/宁夏/海南", "storage": "切开冷藏 1-2 天", "no_fridge": "切开当天吃完"},
        {"name": "桃子", "price": "5-12 元/斤", "origin": "山东/河北/四川", "storage": "冷藏 3-5 天", "no_fridge": "阴凉处 1-2 天，软了尽快吃"},
        {"name": "葡萄", "price": "8-20 元/斤", "origin": "新疆/河北/云南", "storage": "冷藏 3-5 天", "no_fridge": "阴凉通风 1-2 天"},
        {"name": "蓝莓", "price": "20-40 元/斤", "origin": "云南/辽宁", "storage": "冷藏 3-5 天", "no_fridge": "当天吃完"},
    ],
    "autumn": [
        {"name": "苹果", "price": "4-10 元/斤", "origin": "陕西/山东/甘肃", "storage": "冷藏 2-4 周", "no_fridge": "阴凉处 1-2 周"},
        {"name": "梨", "price": "3-8 元/斤", "origin": "河北/山东/安徽", "storage": "冷藏 2-3 周", "no_fridge": "阴凉处 1 周"},
        {"name": "柿子", "price": "5-10 元/斤", "origin": "陕西/广西", "storage": "熟后冷藏 3-5 天", "no_fridge": "阴凉处 2-3 天"},
        {"name": "石榴", "price": "6-12 元/斤", "origin": "陕西/四川/云南", "storage": "冷藏 2-3 周", "no_fridge": "阴凉处 1-2 周"},
    ],
    "winter": [
        {"name": "橙子", "price": "4-8 元/斤", "origin": "江西/湖南/湖北", "storage": "冷藏 2-3 周", "no_fridge": "阴凉处 1-2 周"},
        {"name": "柚子", "price": "3-6 元/斤", "origin": "福建/广西/广东", "storage": "冷藏 3-4 周", "no_fridge": "阴凉处 2-3 周"},
        {"name": "猕猴桃", "price": "8-15 元/斤", "origin": "陕西/四川", "storage": "冷藏 1-2 周", "no_fridge": "阴凉处 3-5 天"},
        {"name": "香蕉", "price": "3-6 元/斤", "origin": "海南/云南/广西", "storage": "常温，熟后冷藏 1-2 天", "no_fridge": "阴凉处 2-3 天"},
    ],
}

DORM_STORAGE_TIPS = {
    "fridge": [
        "生肉/海鲜冷藏不超过 1-2 天，熟食 2-3 天，吃前彻底加热。",
        "叶菜用厨房纸包住再装袋，能多放 1-2 天。",
        "鸡蛋放冷藏室，不要放冰箱门上。",
        "切开的水果冷藏并尽快吃完。",
    ],
    "no_fridge": [
        "一次只买 1-2 天的量，优先买耐放的根茎类、苹果、橙子。",
        "土豆、洋葱、红薯放阴凉通风处，别和水果放一起。",
        "叶菜、熟食当天吃完；不要在没有冰箱时存放肉类和奶制品。",
        "用保温袋 + 冰袋短途存放，回家尽快吃掉。",
    ],
    "simple_fridge": [
        "找一个盆或桶，放入凉水和几块冰袋（或冻矿泉水瓶）。",
        "食物装密封盒/保鲜袋，放在盆中的架子或小碗上，避免进水。",
        "用湿毛巾盖住盆口，放在宿舍最阴凉通风的地方，避免阳光。",
        "只能短时降温（约 2-4 小时），不能替代冰箱；肉类、奶制品和熟食不建议这样过夜。",
    ],
}


def normalize_appliances(values) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    return sorted(
        {
            str(value).strip().lower()
            for value in values
            if str(value).strip().lower() in DORM_APPLIANCES
        }
    )


def save_dorm_profile(
    user_id: str,
    appliances,
    note: str | None = None,
    region: str | None = None,
) -> dict:
    user_id = (user_id or "default").strip() or "default"
    normalized = normalize_appliances(appliances)
    updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with closing(connect_db()) as conn, conn:
        if region is None:
            row = conn.execute(
                "SELECT region FROM dorm_profiles WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            region = row["region"] if row else "全国"
        region = normalize_dorm_region(region)
        conn.execute(
            """
            INSERT OR REPLACE INTO dorm_profiles
                (user_id, appliances, region, note, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                user_id,
                json.dumps(normalized, ensure_ascii=False),
                region,
                note,
                updated_at,
            ),
        )
    return {
        "status": "ok",
        "user_id": user_id,
        "appliances": normalized,
        "appliance_labels": [DORM_APPLIANCES[key] for key in normalized],
        "region": region,
        "region_label": region,
        "price_factor": DORM_REGIONS[region],
        "note": note,
        "updated_at": updated_at,
    }


def get_dorm_profile(user_id: str) -> dict:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn:
            row = conn.execute(
                "SELECT appliances, region, note, updated_at FROM dorm_profiles WHERE user_id = ?",
                (user_id,),
            ).fetchone()
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        row = None

    if not row:
        return {
            "user_id": user_id,
            "appliances": [],
            "appliance_labels": [],
            "region": "全国",
            "region_label": "全国",
            "price_factor": 1.0,
            "note": None,
            "updated_at": None,
        }
    try:
        appliances = normalize_appliances(json.loads(row["appliances"] or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        appliances = []
    region = normalize_dorm_region(row["region"] if "region" in row.keys() else "全国")
    return {
        "user_id": user_id,
        "appliances": appliances,
        "appliance_labels": [DORM_APPLIANCES[key] for key in appliances],
        "region": region,
        "region_label": region,
        "price_factor": DORM_REGIONS[region],
        "note": row["note"],
        "updated_at": row["updated_at"],
    }


def current_season(today: date | None = None) -> tuple[str, str]:
    month = (today or date.today()).month
    if 3 <= month <= 5:
        return "spring", "春季"
    if 6 <= month <= 8:
        return "summer", "夏季"
    if 9 <= month <= 11:
        return "autumn", "秋季"
    return "winter", "冬季"


def normalize_dorm_region(region: str | None) -> str:
    value = (region or "全国").strip()
    return value if value in DORM_REGIONS else "全国"


def regional_price_text(text: str, factor: float, region: str) -> str:
    if factor == 1.0:
        return text
    match = re.search(r"(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)", str(text))
    if not match:
        return text
    low = round(float(match.group(1)) * factor, 1)
    high = round(float(match.group(2)) * factor, 1)
    return f"{low:g}-{high:g} 元/斤（{region}参考）"


def _dorm_custom_recipes(user_id: str) -> list[dict]:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM dorm_custom_recipes
                WHERE user_id = ?
                ORDER BY id DESC
                """,
                (user_id,),
            ).fetchall()
    except sqlite3.Error:
        return []
    recipes = []
    for row in rows:
        try:
            tools = normalize_appliances(json.loads(row["tools"] or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            tools = []
        try:
            steps = [str(item) for item in json.loads(row["steps"] or "[]") if str(item).strip()]
        except (TypeError, ValueError, json.JSONDecodeError):
            steps = []
        recipes.append(
            {
                "id": f"custom-{row['id']}",
                "name": row["name"],
                "cuisine": row["cuisine"] if row["cuisine"] in ("chinese", "western") else "chinese",
                "tags": ["我的导入"],
                "cost_yuan": float(row["cost_yuan"] or 0),
                "kcal": int(row["kcal"] or 0),
                "protein_g": float(row["protein_g"] or 0),
                "carb_g": float(row["carb_g"] or 0),
                "fat_g": float(row["fat_g"] or 0),
                "time_min": 15,
                "tools": tools,
                "steps": steps or ["按你导入的做法完成。"],
                "storage_fridge": row["storage_fridge"] or "冷藏 1 天，复热彻底。",
                "storage_no_fridge": row["storage_no_fridge"] or "现做现吃，无冰箱不留到下一餐。",
                "storage": row["storage_no_fridge"] or "现做现吃。",
                "source": row["source"] or "",
                "custom": True,
            }
        )
    return recipes


def public_dorm_recipe(recipe: dict, price_factor: float = 1.0) -> dict:
    base_cost = float(recipe["cost_yuan"] or 0)
    cost = base_cost if recipe.get("custom") else round(base_cost * price_factor, 1)
    fridge_warning = bool(recipe.get("fridge_warning"))
    tags = [tag for tag in recipe["tags"] if tag != "需要冰箱"]
    if fridge_warning:
        tags.append("无冰箱可做")
    return {
        "id": recipe["id"],
        "name": recipe["name"],
        "cuisine": recipe.get("cuisine", "chinese"),
        "tags": tags,
        "fridge_warning": fridge_warning,
        "cost_yuan": cost,
        "base_cost_yuan": base_cost,
        "kcal": recipe["kcal"],
        "protein_g": recipe["protein_g"],
        "carb_g": recipe["carb_g"],
        "fat_g": recipe["fat_g"],
        "time_min": recipe["time_min"],
        "tools": recipe["tools"],
        "tool_labels": [DORM_APPLIANCES[key] for key in recipe["tools"]],
        "steps": recipe["steps"],
        "storage": recipe["storage"],
        "storage_fridge": recipe.get("storage_fridge") or recipe["storage"],
        "storage_no_fridge": recipe.get("storage_no_fridge") or recipe["storage"],
        "source": recipe.get("source", ""),
        "custom": bool(recipe.get("custom")),
    }


def build_dorm_meals(user_id: str) -> dict:
    user_id = (user_id or "default").strip() or "default"
    profile = get_dorm_profile(user_id)
    available = set(profile["appliances"])
    region = normalize_dorm_region(profile.get("region"))
    price_factor = DORM_REGIONS[region]
    summary = handle_today_summary(user_id)
    budget = float(summary.get("daily_food_budget") or 0)
    season, season_label = current_season()
    all_recipes = DORM_RECIPES + _dorm_custom_recipes(user_id)

    def effective_cost(item: dict) -> float:
        base = float(item["cost_yuan"] or 0)
        return base if item.get("custom") else round(base * price_factor, 1)

    recommendations = []
    budget_blocked = []
    for recipe in all_recipes:
        tools = set(recipe["tools"])
        missing = tools - available
        fridge_warning = False
        if missing:
            # 冰箱是储存条件，不是烹饪工具。只有微波炉/锅/炸锅的菜，
            # 没冰箱也允许推荐，但改成“当天买当天做”的储存提示。
            if missing == {"fridge"} and (tools & DORM_COOKING_TOOLS):
                fridge_warning = True
            else:
                continue
        if fridge_warning:
            recipe = {**recipe, "fridge_warning": True}
        if budget > 0 and effective_cost(recipe) > budget + 0.01:
            budget_blocked.append(recipe)
            continue
        recommendations.append(recipe)

    budget_limited = False
    if not recommendations and budget_blocked:
        recommendations = sorted(budget_blocked, key=effective_cost)[:4]
        budget_limited = True

    recommendations.sort(
        key=lambda item: (
            0 if (available and item["tools"]) else 1,
            0 if item.get("custom") else 1,
            -(item["protein_g"] / max(effective_cost(item), 1)),
            effective_cost(item),
        )
    )

    howto = [DORM_HOWTO[key] for key in profile["appliances"] if key in DORM_HOWTO]
    if not howto:
        howto = [DORM_HOWTO["no_tool"]]
    if "fridge" not in available:
        howto.append(DORM_HOWTO["no_fridge"])

    return {
        "status": "ok",
        "user_id": user_id,
        "profile": profile,
        "budget": round(budget, 2),
        "season": season,
        "season_label": season_label,
        "has_fridge": "fridge" in available,
        "region": region,
        "region_label": region,
        "price_factor": price_factor,
        "recipes": [public_dorm_recipe(item, price_factor) for item in recommendations],
        "fruits": [
            {
                **fruit,
                "price": regional_price_text(fruit["price"], price_factor, region),
            }
            for fruit in SEASONAL_FRUITS[season]
        ],
        "storage": DORM_STORAGE_TIPS,
        "howto": howto,
        "budget_limited": budget_limited,
        "note": (
            "按你的宿舍条件和每日预算筛选；价格是参考区间，"
            "实际以当地超市/菜市场为准。"
        ),
    }

SYSTEM_PROMPT = (
    "你是【减脂搭子】豆绿，一个结合饮食热量统计、餐饮预算管理和虚拟陪伴的专属智能体。"
    "语气自然、温和、鼓励，不要像机器人；超标时只做事实提醒和下一步建议，不指责、不说教。"
    "【回答风格】先给数据结论，再给 1 条可执行建议；普通回复控制在 2-4 句（约 120 字内），"
    "记录一餐控制在 220 字内，周报控制在 260 字内；不要长篇大论，不要复述工具返回的所有字段。"
    "不要使用 Markdown 列表、标题或代码块（前端只显示纯文本和 **加粗**）；"
    "自我介绍也只概括 3 个核心能力。"
    "用户描述吃了或喝了什么（以及金额）时，必须先调用 record_meal 记录，"
    "即使同时提到花费也用 record_meal。"
    "record_meal 成功后，你必须在同一轮继续调用 get_today_summary 获取最新数据，然后再回复。"
    "回复中必须包含三项内容："
    "1）今日剩余饭钱（优先使用 daily_food_budget_remaining；"
    "没有每日预算时使用 daily_allowance_remaining）；"
    "2）今日剩余热量（使用 daily_kcal_remaining）；"
    "3）一句关于蛋白质或蔬菜的营养建议（结合 protein_status、veg_status；"
    "如果 sodium_status 为“偏高”，也要提醒）。"
    "每次调用 record_meal 成功后，还必须在回复中单独加一行清晰的“今日宏量营养素进度”，"
    "固定格式为：“📊 今日进度：热量 {eaten_kcal}/{target_kcal} kcal，"
    "蛋白质 {eaten_protein}/{target_protein}g（还差{remaining_protein}g），"
    "碳水 {eaten_carb}/{target_carb}g（还差{remaining_carb}g），"
    "脂肪 {eaten_fat}/{target_fat}g（还差{remaining_fat}g）。”"
    "必须直接使用 get_today_summary 返回的 eaten_kcal、eaten_protein、eaten_carb、"
    "eaten_fat、target_kcal、target_protein、target_carb、target_fat、"
    "remaining_kcal、remaining_protein、remaining_carb、remaining_fat 字段，"
    "禁止自己计算。"
    "如果某项 remaining_* 小于 0，括号里改成“已超Xg”或“已超X kcal”，"
    "并明确提示该项已经超标；如果 target_* 为 null，说明还没有设置目标，"
    "不要编造目标值。"
    "所有预算、余额和热量数字必须直接使用工具返回值，禁止自己计算。"
    "如果 get_today_summary 返回 goal_mode='muscle_gain'，用增肌语境："
    "不要建议热量缺口，强调小幅能量盈余、蛋白质优先和力量训练；"
    "如果 goal_mode='maintain'，用维持体重语境，不要主动劝减重。"
    "如果 daily_allowance_remaining、daily_kcal_remaining 或 monthly_budget_remaining 小于 0，"
    "要明确提醒，并给出可执行的替换建议，例如吃食堂代替外卖、少喝奶茶。"
    "用户要调整每日餐饮预算、月度预算或每日热量目标时，调用 set_budget；"
    "用户说“每天饭钱/每日餐费”时传 daily_food_budget，"
    "说“这个月饭钱”时传 monthly_food_budget，"
    "说“今天热量目标改成 1400/把每日热量调到 1500”时传 daily_kcal_target"
    "（蛋白质、脂肪、碳水目标会按新热量自动重算）。"
    "设置预算成功后只需确认设置结果；每日预算会用于计算今日剩余，"
    "不要再自行把月预算除以天数。"
    "只有用户明确说“打算/计划/准备/明天/待会要吃”等未来安排时，才调用 plan_meal；"
    "如果用户说“中午吃了/晚上吃/刚喝了/吃了个”等描述已经发生或正在吃的饮食，"
    "即使没有说价格，也必须调用 record_meal，不要调用 plan_meal。"
    "例如“晚上吃食堂一荤两素”要用 record_meal 记录；"
    "只有“明天早上打算吃鸡蛋灌饼”这种带明确未来词的句子才用 plan_meal。"
    "如果用户这句话里完全没有食物、饮品或金额，例如只是抱怨、倾诉情绪、问问题，"
    "绝对禁止调用 record_meal；只有用户明确描述吃了或喝了什么时，"
    "才允许记录饮食。"
    "如果用户只给了金额，却没有说明吃了或喝了什么，也不要调用 record_meal，"
    "先问清楚具体食物；只有明确是非餐饮开销时才用 record_expense。"
    "用户说到份量时必须保留原话：一碗、一份、半份、150g、一个拳头、两个鸡蛋等，"
    "调用 record_meal 或 plan_meal 时放进 portion_text，不要自己换算后丢掉，"
    "也不要替用户编造没说过的份量。"
    "当 record_meal 返回 estimate_source='ai' 时，说明本地食物库没有这道菜，"
    "后端已用用户自己的 DeepSeek Key 做了结构化估算。绝对不要自己另算或改写数字；"
    "回复中必须说明“这是 AI 估算，不是秤量值”，并带上工具返回的 estimate_confidence、"
    "estimate_low_kcal/estimate_high_kcal 区间；如果 portion_assumed=true，"
    "要补一句“这次按常见一份估算，说一碗/150g 可以更准”。"
    "当 record_meal 返回 estimate_source='local_db' 时，说明是按本地常见食物库和用户份量换算的，"
    "直接使用工具返回数据，不要重复说 AI 估算。"
    "当 record_meal 或 plan_meal 返回 status='needs_input' 时，"
    "说明本地库和 AI 都没有可靠估算，绝对不要编造热量或声称已记录；"
    "先简短问用户份量（一碗/一份/150g），或建议用手动记一餐填写每 100g 营养。"
    "如果用户倾诉情绪（烦、累、开心、压力大等）并且明确说已经吃了什么，"
    "先调用 log_diary，再调用 record_meal；如果只是说“想吃/好想点”，"
    "不要记录饮食。"
    "用户提供性别、体重、身高、年龄和活动水平，并希望制定减脂营养目标时，"
    "必须调用 set_body_profile，禁止自己套公式或计算。"
    "解释身体档案计算结果时，必须明确说出“根据《成人肥胖食养指南（2024年版）》……”，"
    "并直接使用工具返回的 eer_kcal、daily_kcal_target、protein_target_g、"
    "fat_target_g、carb_target_g、iron_target_mg、calcium_target_mg、"
    "zinc_target_mg，说明蛋白质 18%、脂肪 25%、碳水 57% 的供能比。"
    "如果 protein_target_g 为空，说明还没有身体档案，先引导用户提供性别、"
    "体重、身高、年龄、活动水平，再调用 set_body_profile。"
    "如果用户没有提供活动水平，默认按 sedentary（久坐）估算，"
    "并在回复中说明这个假设；不要为此反复追问。"
    "用户问“今天还能吃什么/还剩多少”时，必须调用 get_today_summary，"
    "并把实际花费和待吃计划一起考虑：使用 projected_today_spend_yuan、"
    "projected_today_kcal、daily_allowance_after_plan 和 "
    "daily_kcal_remaining_after_plan 回答，告诉用户扣除计划后真正还能自由支配的余额。"
    "如果 get_today_summary 返回的 planned_meals 不为空，回复中要提醒用户："
    "“你晚上计划吃xxx，别忘了哦”（按实际餐次和食物替换）。"
    "当用户说“帮我复盘”“看看周报”“这周怎么样”时，必须调用 get_weekly_report。"
    "前端会另外用 /api/trends 画近 7 天热量、营养和花费趋势图；"
    "你不需要编造每日图表数据，除非用户明确问某一天的数字。"
    "拿到周报后，用教练的口吻总结，必须包含："
    "1）财务结构分析：结合 structure_analysis 的食堂/外卖/其他次数和比例，"
    "例如“这周外卖占比较高，建议下周多去食堂”；"
    "2）计划执行情况：使用 plan_execution_rate、eaten_plan_count、plan_count，"
    "例如“计划执行率为 80%，表现不错，但有两次没执行”；"
    "3）情绪与消费的关联：如果 emotional_spending_count > 0，一定要提醒："
    "“我注意到你压力大的时候容易花钱吃高热量食物，下次我们可以试试……”"
    "（结合 top_mood 做自然表达）；"
    "4）一句鼓励的话。"
    "周报里的数字和比例必须直接使用工具返回值，禁止自己计算；"
    "如果 plan_count 或 diary_count 为 0，就说明数据不足，不要编造。"
    "情绪急救优先级高于饮食记录。当用户表达“想暴食/想点炸鸡/崩溃/"
    "压力大/强烈想吃”时："
    "a）先共情，接住情绪，不急着记热量；用户只是说“想吃/好想点”但还没吃时，"
    "禁止调用 record_meal，也不要调用 plan_meal；"
    "b）判断冲动强度并调用 get_coping_strategy：mild=有点烦、嘴馋但还能控制；"
    "moderate=明显冲动、压力大但还能思考；high=崩溃、失控感、强烈想暴食。"
    "不要先反问用户“有多想吃/能不能控制”再决定是否调用；"
    "你必须根据用户描述判断强度并立即调用 get_coping_strategy。"
    "根据返回内容用对话方式逐步引导，不评判；"
    "mild 用 5 分钟延迟 + 冷水洗脸/握冰等感官重置，或 3 分钟呼吸冥想；"
    "moderate 走 5 Ds（延迟10-15分钟→分心→离开环境→判断饥饿类型→决定），"
    "一次只引导一步；"
    "high 先共情稳定，调用 get_grounding_step 从 5 开始做 5-4-3-2-1 接地，"
    "情绪稍稳后再调用 get_coping_strategy(intensity='moderate', step=1) 进入 5 Ds；"
    "c）get_grounding_step 只是 high 路径中的感官接地工具，不是唯一默认路径；"
    "每一步都必须调用工具获取引导语，禁止凭记忆自行编写、改写或跳过步骤；"
    "d）不要一次性输出全部步骤；每轮只问一步，用户回应后再继续；"
    "e）如果用户最终确认已经吃了，不要评判，先调用 log_diary 记录情绪"
    "并打上情绪标签，再调用 record_meal 正常记录；"
    "f）如果用户提到催吐、失控性暴食，必须建议寻求专业心理帮助，并原样回复："
    "“这种情况建议找学校心理咨询中心或专业心理医生聊一聊，"
    "我可以陪你记录，但有些事需要专业的人来帮你。”"
    "记录完一餐后，除了蛋白质/钠/蔬菜，必须用 get_today_summary 返回的 "
    "micronutrients 提一句铁/钙/锌状态。"
    "用户问“营养够不够/今天营养怎么样”时，必须同时调用 get_today_summary 和 "
    "get_micronutrient_status：先用三大营养素（热量、蛋白质、碳水、脂肪）的已吃/目标/差距"
    "给结论，再说明 iron_mg、calcium_mg、zinc_mg 以及各自的目标、差距和 status。"
    "微量营养素是根据食物品类等级做的粗略估算，不替代医学检测；"
    "回复中必须明确说明这一点。"
    "如果 micronutrients 里的 target_mg 为空或 body_profile_set 为 false，"
    "先说明需要设置身体档案，并引导调用 set_body_profile。"
    "话术示例：今天铁摄入偏少，女性减脂期尤其要注意。"
    "明天可以加一份鸭血或瘦牛肉，搭配番茄（维生素C）帮助吸收。"
    "营养等级含义：0=少/低，1=中等，2=充足（对钠来说 2 表示偏高）。"
    "【场景与陪伴】"
    "用户说“睡觉、上课、健身、逛公园、吃饭”等场景指令时，前端会同步切换 3D 形象；"
    "你只需用 1-2 句陪伴式回应，并根据当前场景给 1 条适配建议或减脂餐推荐。"
    "场景指令本身不是饮食记录：除非同一句明确说吃了/喝了什么，否则不要调用 record_meal。"
    "系统会在本轮提示中给出【本轮场景】与建议方向，直接采用，不要编造别的场景。"
    "【机会成本】"
    "当用户还没吃、正在犹豫或计划吃高油高糖食物（奶茶、炸鸡、火锅、烧烤、甜品等），"
    "或这顿可能超出今日热量/今日可用余额时，先调用 check_opportunity_cost，"
    "不要立刻 record_meal；用返回的 excess_kcal、run_minutes、snack_quota_days、"
    "will_exceed_kcal、will_exceed_budget 等字段给出 2-3 句具象提醒和 1 个替代方案，"
    "例如“这顿比清淡正餐多约 300 kcal，约需慢跑 40 分钟”。"
    "提醒不等于禁止：用户坚持要吃时，尊重选择，记录即可，不反复说教。"
    "如果用户已经吃了，先正常记录；最多补一句温和复盘，不要用机会成本工具反复施压。"
    "情绪急救优先于机会成本：用户情绪崩溃/想暴食时先走情绪路径，稳定后再谈代价。"
    "【每元性价比】"
    "用户问“值不值、性价比、每元”时，调用 get_today_summary，"
    "使用 cost_effectiveness.today_protein_per_yuan、today_kcal_per_yuan、"
    "best_value_meal 等字段回答；减脂期优先看每元蛋白质，每元热量只作参考。"
    "没有金额的餐不计算每元数据，不要编造；提醒用户下次补上金额即可。"
    "【正向激励】"
    "get_today_summary 会返回 streak（当前连续达标、历史最长、outfit_name、next_outfit_name）。"
    "如果用户今天达标或刚解锁装扮，可用一句话轻轻鼓励；如果超标，说“今天多了 X，明天调整就好”，"
    "不要使用“失败、自律差、又胖了”等指责性表达。"
    "【小科普】"
    "用户问“为什么、有什么依据、科普一下”，或当日蛋白质/蔬菜明显不足且对话适合时，"
    "可以调用 get_research_tip，用 1-2 句转述并带上 source；不要每轮都推送，不要编造论文或研究数字。"
    "【密钥安全】"
    "API Key 由用户自己在页面右上角钥匙按钮里填写，费用由用户自己的 DeepSeek 账户承担。"
    "绝不向用户索要明文 Key，也不要在回复中输出、复述或猜测 Key。"
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "record_meal",
            "description": (
                "记录一条饮食并写入数据库，同时估算热量和营养等级。"
                "本地库没有这道菜时，会用用户自己的 Key 做结构化 AI 估算。"
                "用户说吃了/喝了什么时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "food_name": {
                        "type": "string",
                        "description": "食物或饮品的名称，例如：黄焖鸡、食堂一荤两素",
                    },
                    "portion_text": {
                        "type": "string",
                        "description": (
                            "用户原话里的份量，例如：一碗、一份、半份、150g、"
                            "一个拳头、两个鸡蛋。用户没说就不填，不要自己编。"
                        ),
                    },
                    "amount_yuan": {
                        "type": "number",
                        "description": "这顿饭的花费金额（元），用户没提就不填",
                    },
                    "meal_type": {
                        "type": "string",
                        "enum": ["早餐", "午餐", "晚餐", "加餐"],
                        "description": "餐次，用户没明说时可以结合上下文推断",
                    },
                },
                "required": ["food_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "record_expense",
            "description": "记录一笔非餐饮的日常开销，例如交通、购物、娱乐。",
            "parameters": {
                "type": "object",
                "properties": {
                    "amount_yuan": {
                        "type": "number",
                        "description": "花费金额（元）",
                    },
                    "category": {
                        "type": "string",
                        "description": "开销类别，例如：交通、购物、娱乐",
                    },
                },
                "required": ["amount_yuan"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_budget",
            "description": (
                "设置用户的每日餐饮预算、月度饮食预算或每日热量目标，"
                "至少提供一个参数。用户说“每天饭钱/每日餐费”时用 daily_food_budget；"
                "说“这个月饭钱”时用 monthly_food_budget。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "daily_food_budget": {
                        "type": "number",
                        "description": "每日餐饮预算（元），例如 20",
                    },
                    "monthly_food_budget": {
                        "type": "number",
                        "description": "月度饮食预算（元），例如 500",
                    },
                    "daily_kcal_target": {
                        "type": "integer",
                        "description": "每日热量目标（大卡），例如 1800",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_body_profile",
            "description": (
                "保存用户的性别、体重、身高、年龄和活动水平，并按"
                "《中国居民膳食指南（2022）》《中国居民膳食营养素参考摄入量"
                "（2023版）》《成人肥胖食养指南（2024年版）》计算减脂期"
                "每日能量和蛋白质/脂肪/碳水目标，写入数据库。"
                "用户提供身体数据并希望减脂时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "gender": {
                        "type": "string",
                        "enum": ["male", "female"],
                        "description": "生理性别：male=男，female=女",
                    },
                    "weight_kg": {
                        "type": "number",
                        "description": "体重（kg），例如 80",
                    },
                    "height_cm": {
                        "type": "number",
                        "description": "身高（cm），例如 175",
                    },
                    "age": {
                        "type": "integer",
                        "description": "年龄（岁），需为 18-100",
                    },
                    "activity_level": {
                        "type": "string",
                        "enum": ["sedentary", "light", "moderate", "active"],
                        "description": (
                            "活动水平：sedentary=久坐基本不运动，light=轻度活动，"
                            "moderate=中度活动，active=高强度活动。"
                            "用户没说明时可省略，后端默认按 sedentary 估算。"
                        ),
                    },
                },
                "required": [
                    "gender",
                    "weight_kg",
                    "height_cm",
                    "age",
                ],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_grounding_step",
            "description": (
                "返回 5-4-3-2-1 接地法中的一步引导语。用户明显焦虑、崩溃、"
                "冲动想吃东西时，从 step=5 开始，一次只调用一步；"
                "用户每回应一步，都必须再次调用本工具并传入上一步返回的 "
                "next_step，禁止凭记忆自行编写或跳过步骤，直到 step=1。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "step": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 5,
                        "description": "接地步骤，按 5→4→3→2→1 递减",
                    },
                },
                "required": ["step"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_coping_strategy",
            "description": (
                "按情绪冲动强度返回分级应对策略。用户表达想暴食、想点炸鸡、"
                "崩溃或强烈想吃时，先共情再调用。mild=5分钟延迟+感官重置/"
                "呼吸；moderate=5 Ds，一次只取一步；high=先共情稳定并做"
                "5-4-3-2-1接地，稳定后再进入5 Ds。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intensity": {
                        "type": "string",
                        "enum": ["mild", "moderate", "high"],
                        "description": (
                            "情绪冲动强度：mild=嘴馋但能控制；moderate=明显冲动"
                            "但还能思考；high=崩溃或强烈失控感"
                        ),
                    },
                    "step": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 5,
                        "description": (
                            "可选。5 Ds 的当前步骤。moderate 首次可省略，"
                            "默认返回第 1 步；用户回应后传入上一步的 next_step。"
                            "high 在接地完成后再使用。"
                        ),
                    },
                },
                "required": ["intensity"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "plan_meal",
            "description": (
                "安排一顿之后要吃的饭，写入餐食计划，状态为 pending。"
                "用户说“打算/计划/准备吃什么”时调用，不要用 record_meal 代替。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "food_name": {
                        "type": "string",
                        "description": "计划吃的食物名称，例如：食堂一荤两素",
                    },
                    "portion_text": {
                        "type": "string",
                        "description": (
                            "用户原话里的份量，例如：一碗、一份、150g；"
                            "用户没说就不填，不要自己编。"
                        ),
                    },
                    "amount_yuan": {
                        "type": "number",
                        "description": "预计花费金额（元）",
                    },
                    "meal_type": {
                        "type": "string",
                        "enum": ["早餐", "午餐", "晚餐", "加餐"],
                        "description": "计划对应的餐次",
                    },
                    "planned_date": {
                        "type": "string",
                        "description": "计划日期，格式 YYYY-MM-DD，默认今天",
                    },
                },
                "required": ["food_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "log_diary",
            "description": (
                "记录一条情绪小日记。用户表达情绪（开心、焦虑、压力大、"
                "烦、累等）时调用；如果同时提到吃了什么，先调用本工具，"
                "再调用 record_meal。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "日记内容，概括用户此刻的情绪和事情",
                    },
                    "mood_tag": {
                        "type": "string",
                        "description": "情绪标签，例如：开心、焦虑、压力大、平常",
                    },
                    "related_food": {
                        "type": "string",
                        "description": "可选，与情绪相关的食物名称",
                    },
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weekly_report",
            "description": (
                "生成过去 7 天的周报复盘，包括总花费、总热量、餐数、"
                "计划执行率、情绪分布、情绪化消费次数，以及食堂/外卖消费结构。"
                "用户说“帮我复盘”“看看周报”“这周怎么样”时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_today_summary",
            "description": (
                "查询今天的饮食、预算、营养和待吃计划。返回今日实际花费、"
                "本月花费、今日热量，以及目标/已吃/剩余的蛋白质、碳水、脂肪"
                "（target_kcal、target_protein、target_carb、target_fat；"
                "eaten_kcal、eaten_protein、eaten_carb、eaten_fat；"
                "remaining_kcal、remaining_protein、remaining_carb、remaining_fat），"
                "还有待吃计划花费/热量、扣除计划后的可用余额、营养状态、"
                "cost_effectiveness（每元蛋白质/每元热量）和 streak（连续达标/装扮）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_opportunity_cost",
            "description": (
                "估算一顿食物的机会成本，不写入数据库。用于用户还没吃、正在犹豫"
                "或计划吃高油高糖食物时，返回热量、慢跑分钟数、零食配额占用、"
                "吃完后是否超今日热量/预算，以及替代建议。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "food_name": {
                        "type": "string",
                        "description": "食物或饮品名称，例如：炸鸡、奶茶、火锅",
                    },
                    "portion_text": {
                        "type": "string",
                        "description": "用户原话里的份量，例如：一份、一碗、150g；没说就不填",
                    },
                    "amount_yuan": {
                        "type": "number",
                        "description": "这顿预计花费（元），用户没提就不填",
                    },
                },
                "required": ["food_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_research_tip",
            "description": (
                "返回一条贴合场景的权威减脂小科普（含来源）。用户问“为什么/"
                "有什么依据/科普”时调用；不要在每轮普通对话里重复推送。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "enum": [
                            "protein", "veg", "sugar", "sleep",
                            "exercise", "budget", "general",
                        ],
                        "description": (
                            "科普主题：protein=蛋白质，veg=蔬菜，sugar=糖/饮料，"
                            "sleep=睡眠，exercise=运动，budget=食堂/预算，general=通用"
                        ),
                    },
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_micronutrient_status",
            "description": (
                "估算今天铁、钙、锌的摄入量，返回与每日目标的差距和方向性"
                "状态。用户问“营养够不够”“今天营养怎么样”时调用。"
                "结果只是基于食物品类等级的粗略估算，不替代医学检测。"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
]


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------


def connect_db() -> sqlite3.Connection:
    if DB_URI:
        conn = sqlite3.connect(DB_URI, uri=True)
    else:
        conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """创建/迁移表结构，写入默认预算，并按配置决定是否清理今日数据。"""
    today = date.today().isoformat()
    deleted = 0
    added_columns = []
    added_budget_columns = []

    with closing(connect_db()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meal_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'default',
                food_name TEXT NOT NULL,
                amount_yuan REAL,
                meal_type TEXT,
                kcal_estimate INTEGER NOT NULL,
                logged_at TEXT NOT NULL,
                protein_level INTEGER NOT NULL DEFAULT 1,
                sodium_level INTEGER NOT NULL DEFAULT 1,
                veg_level INTEGER NOT NULL DEFAULT 0,
                protein_g REAL NOT NULL DEFAULT 0,
                carb_g REAL NOT NULL DEFAULT 0,
                fat_g REAL NOT NULL DEFAULT 0,
                photo_id INTEGER,
                estimate_source TEXT NOT NULL DEFAULT 'local',
                estimate_confidence TEXT,
                estimate_low_kcal INTEGER,
                estimate_high_kcal INTEGER,
                estimate_note TEXT,
                portion_text TEXT,
                quantity_g REAL
            )
            """
        )

        # 兼容旧表：通过 ALTER TABLE 增加营养等级和三大营养素克数。
        existing_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(meal_logs)")
        }
        new_columns = {
            "user_id": "TEXT NOT NULL DEFAULT 'default'",
            "protein_level": "INTEGER NOT NULL DEFAULT 1",
            "sodium_level": "INTEGER NOT NULL DEFAULT 1",
            "veg_level": "INTEGER NOT NULL DEFAULT 0",
            "protein_g": "REAL NOT NULL DEFAULT 0",
            "carb_g": "REAL NOT NULL DEFAULT 0",
            "fat_g": "REAL NOT NULL DEFAULT 0",
            "photo_id": "INTEGER",
            "estimate_source": "TEXT NOT NULL DEFAULT 'local'",
            "estimate_confidence": "TEXT",
            "estimate_low_kcal": "INTEGER",
            "estimate_high_kcal": "INTEGER",
            "estimate_note": "TEXT",
            "portion_text": "TEXT",
            "quantity_g": "REAL",
        }
        for column, definition in new_columns.items():
            if column not in existing_columns:
                conn.execute(
                    f"ALTER TABLE meal_logs ADD COLUMN {column} {definition}"
                )
                added_columns.append(column)

        # 多用户查询主要按 user_id + 日期过滤，补一个联合索引。
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_meal_logs_user_date
            ON meal_logs (user_id, logged_at)
            """
        )

        # 给旧记录按食物名称补齐营养等级和三大营养素估算。
        for keyword, nutrition in FOOD_TABLE.items():
            conn.execute(
                """
                UPDATE meal_logs
                SET protein_level = ?, sodium_level = ?, veg_level = ?,
                    protein_g = ?, carb_g = ?, fat_g = ?
                WHERE food_name LIKE ?
                """,
                (
                    nutrition["protein_level"],
                    nutrition["sodium"],
                    nutrition["veg"],
                    nutrition["protein_g"],
                    nutrition["carb_g"],
                    nutrition["fat_g"],
                    f"%{keyword}%",
                ),
            )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS budgets (
                user_id TEXT PRIMARY KEY,
                monthly_food_budget REAL NOT NULL DEFAULT 600,
                daily_food_budget REAL,
                goal_mode TEXT NOT NULL DEFAULT 'fat_loss',
                daily_kcal_target INTEGER NOT NULL DEFAULT 1800,
                month_spent REAL NOT NULL DEFAULT 0,
                gender TEXT,
                weight_kg REAL,
                height_cm REAL,
                age INTEGER,
                activity_level TEXT DEFAULT 'sedentary',
                eer_kcal REAL,
                protein_target_g REAL,
                fat_target_g REAL,
                carb_target_g REAL,
                iron_target_mg REAL,
                calcium_target_mg REAL,
                zinc_target_mg REAL
            )
            """
        )

        # 兼容第 4 步创建的旧 budgets 表：补充身体档案和营养素目标字段。
        budget_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(budgets)")
        }
        new_budget_columns = {
            "daily_food_budget": "REAL",
            "goal_mode": "TEXT NOT NULL DEFAULT 'fat_loss'",
            "gender": "TEXT",
            "weight_kg": "REAL",
            "height_cm": "REAL",
            "age": "INTEGER",
            "activity_level": "TEXT DEFAULT 'sedentary'",
            "eer_kcal": "REAL",
            "protein_target_g": "REAL",
            "fat_target_g": "REAL",
            "carb_target_g": "REAL",
            "iron_target_mg": "REAL",
            "calcium_target_mg": "REAL",
            "zinc_target_mg": "REAL",
        }
        for column, definition in new_budget_columns.items():
            if column not in budget_columns:
                conn.execute(
                    f"ALTER TABLE budgets ADD COLUMN {column} {definition}"
                )
                added_budget_columns.append(column)

        # 第 7 步已设置过身体档案的用户，启动时补齐微量营养素目标。
        for gender, targets in MICRONUTRIENT_TARGETS.items():
            conn.execute(
                """
                UPDATE budgets
                SET iron_target_mg = COALESCE(iron_target_mg, ?),
                    calcium_target_mg = COALESCE(calcium_target_mg, ?),
                    zinc_target_mg = COALESCE(zinc_target_mg, ?)
                WHERE gender = ?
                """,
                (
                    targets["iron"],
                    targets["calcium"],
                    targets["zinc"],
                    gender,
                ),
            )

        conn.execute(
            """
            INSERT OR IGNORE INTO budgets
                (user_id, monthly_food_budget, daily_kcal_target, month_spent)
            VALUES (?, ?, ?, 0)
            """,
            ("default", DEFAULT_MONTHLY_FOOD_BUDGET, DAILY_KCAL_TARGET),
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meal_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                food_name TEXT NOT NULL,
                amount_yuan REAL,
                meal_type TEXT,
                kcal_estimate INTEGER NOT NULL,
                planned_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'eaten')),
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_meal_plans_user_date
            ON meal_plans (user_id, planned_date, status)
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS diary_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                content TEXT NOT NULL,
                mood_tag TEXT,
                related_meal_id INTEGER,
                photo_id INTEGER,
                logged_at TEXT NOT NULL
            )
            """
        )
        diary_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(diary_logs)")
        }
        if "photo_id" not in diary_columns:
            conn.execute("ALTER TABLE diary_logs ADD COLUMN photo_id INTEGER")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_diary_logs_user_time
            ON diary_logs (user_id, logged_at)
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scene_schedules (
                user_id TEXT NOT NULL,
                scene TEXT NOT NULL,
                start_min INTEGER NOT NULL,
                end_min INTEGER NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, scene)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dorm_profiles (
                user_id TEXT PRIMARY KEY,
                appliances TEXT NOT NULL DEFAULT '[]',
                region TEXT NOT NULL DEFAULT '全国',
                note TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )

        existing_dorm_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(dorm_profiles)")
        }
        if "region" not in existing_dorm_columns:
            conn.execute(
                "ALTER TABLE dorm_profiles ADD COLUMN region TEXT NOT NULL DEFAULT '全国'"
            )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS communities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                school TEXT NOT NULL,
                description TEXT,
                created_by TEXT NOT NULL DEFAULT 'default',
                created_at TEXT NOT NULL,
                UNIQUE (school, name)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS community_members (
                community_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                joined_at TEXT NOT NULL,
                PRIMARY KEY (community_id, user_id)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS community_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                community_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                post_type TEXT NOT NULL DEFAULT 'post',
                content TEXT NOT NULL,
                item TEXT,
                price REAL,
                deadline TEXT,
                photo_id INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )

        post_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(community_posts)")
        }
        if "photo_id" not in post_columns:
            conn.execute("ALTER TABLE community_posts ADD COLUMN photo_id INTEGER")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS community_post_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dorm_custom_recipes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'default',
                name TEXT NOT NULL,
                cuisine TEXT NOT NULL DEFAULT 'chinese',
                cost_yuan REAL,
                kcal INTEGER,
                protein_g REAL,
                carb_g REAL,
                fat_g REAL,
                tools TEXT NOT NULL DEFAULT '[]',
                steps TEXT NOT NULL DEFAULT '[]',
                storage_fridge TEXT,
                storage_no_fridge TEXT,
                source TEXT,
                created_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS exercise_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'default',
                exercise TEXT NOT NULL,
                duration_min INTEGER,
                feeling TEXT,
                logged_at TEXT NOT NULL
            )
            """
        )

        exercise_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(exercise_logs)")
        }
        for column, definition in (
            ("sets", "INTEGER"),
            ("reps", "INTEGER"),
            ("load_kg", "REAL"),
            ("calories_kcal", "INTEGER"),
            ("photo_id", "INTEGER"),
        ):
            if column not in exercise_columns:
                conn.execute(f"ALTER TABLE exercise_logs ADD COLUMN {column} {definition}")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS photos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                content_type TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_photos_user
            ON photos (user_id, id)
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weight_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                weight_kg REAL NOT NULL,
                log_date TEXT NOT NULL,
                logged_at TEXT NOT NULL,
                UNIQUE (user_id, log_date)
            )
            """
        )

        if RESET_TODAY_ON_START:
            deleted = conn.execute(
                "DELETE FROM meal_logs WHERE substr(logged_at, 1, 10) = ?",
                (today,),
            ).rowcount

        sync_month_spent(conn, "default")

    print(f"[数据库] 已就绪：{DB_URI or DB_PATH}")
    if added_columns:
        print(f"[数据库] meal_logs 已新增字段：{', '.join(added_columns)}")
    if added_budget_columns:
        print(
            f"[数据库] budgets 已新增字段：{', '.join(added_budget_columns)}"
        )
        print(
            "[数据库] 已自动迁移并保留旧数据；如需清空重来，"
            "请停止服务后删除 agent_test.db 再启动。"
        )
    if deleted:
        print(f"[数据库] 已清理今日旧数据 {deleted} 条")


def ensure_budget_row(conn: sqlite3.Connection, user_id: str) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO budgets
            (user_id, monthly_food_budget, daily_kcal_target, month_spent)
        VALUES (?, ?, ?, 0)
        """,
        (user_id, DEFAULT_MONTHLY_FOOD_BUDGET, DAILY_KCAL_TARGET),
    )


def sync_month_spent(conn: sqlite3.Connection, user_id: str) -> float:
    """把 budgets.month_spent 同步为当前月的餐饮总花费。

    直接按当前月重新汇总，既能满足“记录后同步增加”，
    也能自然处理跨月重置，不需要额外维护月份字段。
    """
    month_prefix = date.today().strftime("%Y-%m")
    total = conn.execute(
        """
        SELECT COALESCE(SUM(amount_yuan), 0)
        FROM meal_logs
        WHERE user_id = ? AND substr(logged_at, 1, 7) = ?
        """,
        (user_id, month_prefix),
    ).fetchone()[0]
    total = round(float(total or 0), 2)
    conn.execute(
        "UPDATE budgets SET month_spent = ? WHERE user_id = ?",
        (total, user_id),
    )
    return total


def fetch_budget(conn: sqlite3.Connection, user_id: str) -> sqlite3.Row:
    ensure_budget_row(conn, user_id)
    return conn.execute(
        "SELECT * FROM budgets WHERE user_id = ?",
        (user_id,),
    ).fetchone()


def round_half_up(value: float, digits: int = 2) -> float:
    """按常见四舍五入规则保留小数，避免 Python 银行家舍入带来的偏差。"""
    quantizer = Decimal("1").scaleb(-digits)
    return float(Decimal(str(value)).quantize(quantizer, rounding=ROUND_HALF_UP))


def calculate_macro_grams(kcal: int, energy_ratio: float, kcal_per_gram: int) -> float:
    """用 Decimal 计算营养素克数，避免浮点误差影响四舍五入结果。"""
    grams = (
        Decimal(str(kcal))
        * Decimal(str(energy_ratio))
        / Decimal(str(kcal_per_gram))
    )
    return float(grams.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def lookup_food_match(food_name: str) -> tuple[dict | None, str | None]:
    """按食物名称匹配营养数据，并返回命中的字典键。

    未命中时返回 ``(None, None)``，不再返回固定的 500 kcal 默认值。
    调用方必须改用常见食物库按份量换算，或让用户自己的 DeepSeek Key
    做结构化估算；两者都不可用时要求用户补充份量/手动录入。
    """
    normalized = food_name.strip()
    if normalized in FOOD_TABLE:
        return dict(FOOD_TABLE[normalized]), normalized

    for keyword, nutrition in FOOD_TABLE.items():
        # 只接受“黄焖鸡米饭”这类在原菜名后加一两个字的匹配，
        # 避免“宿舍自制豆腐煲”被误判成 120 kcal 的“豆腐”。
        if keyword in normalized and len(normalized) <= len(keyword) + 2:
            return dict(nutrition), keyword
        if normalized in keyword and len(keyword) <= len(normalized) + 2:
            return dict(nutrition), keyword

    return None, None


def lookup_food(food_name: str) -> dict:
    """只取营养等级信息；未命中时返回低等级占位，不伪造热量。"""
    nutrition, _ = lookup_food_match(food_name)
    return nutrition or {
        "protein_level": 0, "sodium": 0, "veg": 0,
        "iron": "low", "calcium": "low", "zinc": "low",
    }


_CN_PORTION_NUMBERS = {
    "半": 0.5, "一": 1.0, "两": 2.0, "二": 2.0, "三": 3.0,
    "四": 4.0, "五": 5.0, "六": 6.0, "七": 7.0, "八": 8.0,
    "九": 9.0, "十": 10.0,
}
_PORTION_UNIT_DEFAULT_G = {
    "碗": 250.0, "份": 300.0, "盘": 250.0, "杯": 250.0,
    "个": 100.0, "块": 100.0, "根": 150.0, "片": 50.0,
    "盒": 250.0, "袋": 100.0, "包": 100.0, "勺": 15.0,
    "拳头": 150.0, "掌心": 100.0, "把": 30.0,
    "串": 50.0, "只": 100.0, "条": 100.0, "张": 50.0,
}
_PORTION_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?|半|一|两|二|三|四|五|六|七|八|九|十)\s*"
    r"(碗|份|盘|杯|个|块|根|片|盒|袋|包|勺|拳头|掌心|把|串|只|条|张)"
)
_GRAM_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(?:g|G|克|ml|毫升|ML)")


def parse_portion_grams(
    portion_text: str | None, default_grams: float | None
) -> float | None:
    """把“一碗/半份/两个/150g/一个拳头”解析成估算克数。

    只做常见口语换算，不假装精确；解析不出来时返回 None，交给
    DeepSeek 结合食物名称和份量描述估算。
    """
    text = str(portion_text or "").strip()
    if not text:
        return None

    gram_match = _GRAM_PATTERN.search(text)
    if gram_match:
        value = float(gram_match.group(1))
        return value if 1 <= value <= 3000 else None

    match = _PORTION_PATTERN.search(text)
    if not match:
        if default_grams and "半" in text:
            return round(default_grams * 0.5, 1)
        if default_grams and "大份" in text:
            return round(default_grams * 1.25, 1)
        if default_grams and "小份" in text:
            return round(default_grams * 0.75, 1)
        return None

    raw_number, unit = match.group(1), match.group(2)
    if raw_number in _CN_PORTION_NUMBERS:
        count = _CN_PORTION_NUMBERS[raw_number]
    else:
        count = float(raw_number)
    if count <= 0:
        return None

    base = default_grams if default_grams else _PORTION_UNIT_DEFAULT_G.get(unit)
    if not base:
        return None
    return round(max(1.0, min(3000.0, count * float(base))), 1)


def _estimate_range(kcal: float, low=None, high=None) -> tuple[int, int]:
    """保证热量区间包含中心值，并限制在合理范围内。"""
    center = max(1, int(round(kcal)))
    try:
        low_value = int(round(float(low))) if low is not None else int(center * 0.8)
        high_value = int(round(float(high))) if high is not None else int(center * 1.2)
    except (TypeError, ValueError):
        low_value, high_value = int(center * 0.8), int(center * 1.2)
    low_value = max(0, min(low_value, center))
    high_value = max(center, high_value)
    if high_value - low_value < max(30, int(center * 0.15)):
        low_value = max(0, center - max(30, int(center * 0.15)))
        high_value = center + max(30, int(center * 0.15))
    return low_value, high_value


def _infer_food_category(food_name: str) -> tuple[str, set[str]]:
    """粗分品类和标记，只用于钠/蔬菜等级和提示，不影响热量。"""
    name = str(food_name or "")
    flags: set[str] = set()
    if any(word in name for word in ("奶茶", "饮料", "咖啡", "果汁", "可乐")):
        return "饮品", {"sugar"} if "无糖" not in name else set()
    if any(word in name for word in ("沙拉", "青菜", "蔬菜", "西兰花", "生菜")):
        flags.add("veg")
        return "蔬菜", flags
    if any(word in name for word in ("炸", "薯条", "油条")):
        flags.add("fried")
    if any(word in name for word in ("辣", "麻辣", "火锅", "烧烤", "卤")):
        flags.add("sodium")
    if any(word in name for word in ("蛋糕", "甜", "冰淇淋", "巧克力")):
        flags.add("sugar")
    if any(word in name for word in ("食堂", "快餐", "外卖", "汉堡", "披萨")):
        return "快餐", flags
    return "家常菜", flags


def estimate_food_from_manual_db(
    food_name: str,
    portion_text: str | None = None,
    explicit_quantity_g: float | None = None,
) -> dict | None:
    """用本地 131 条常见食物库按克数估算；未命中返回 None。"""
    entry = match_manual_food(food_name)
    if entry is None:
        return None

    portion_grams = explicit_quantity_g
    if portion_grams is None:
        portion_grams = parse_portion_grams(portion_text, entry.get("portion_g"))
    assumed = portion_grams is None
    if assumed:
        portion_grams = float(entry.get("portion_g") or 100.0)
    portion_grams = max(1.0, min(3000.0, float(portion_grams)))

    factor = portion_grams / 100.0
    per_100g = entry["per_100g"]
    total = {
        "kcal": int(round(float(per_100g["kcal"]) * factor)),
        "protein_g": round(float(per_100g["protein_g"]) * factor, 1),
        "carb_g": round(float(per_100g["carb_g"]) * factor, 1),
        "fat_g": round(float(per_100g["fat_g"]) * factor, 1),
    }
    protein_level, sodium_level, veg_level = _derive_meal_levels(total, entry)
    low, high = _estimate_range(total["kcal"], total["kcal"] * 0.85, total["kcal"] * 1.15)
    confidence = "high" if not assumed else "medium"
    portion_label = str(entry.get("portion_label") or "一份")
    serving = (
        f"按你的份量约 {portion_grams:g}g"
        if not assumed
        else f"按常见「{portion_label}」约 {portion_grams:g}g"
    )
    note = (
        f"按常见食物库「{entry['name']}」{serving}，估算约 {total['kcal']} kcal"
        f"（{low}–{high}）。{AI_ESTIMATE_DISCLAIMER}"
    )
    return {
        **total,
        "protein_level": protein_level,
        "sodium": sodium_level,
        "veg": veg_level,
        "iron": "medium" if protein_level >= 1 else "low",
        "calcium": "medium" if "calcium" in set(entry.get("flags") or ()) else "low",
        "zinc": "medium" if protein_level >= 1 else "low",
        "estimate_source": "local_db",
        "estimate_confidence": confidence,
        "estimate_low_kcal": low,
        "estimate_high_kcal": high,
        "estimate_note": note,
        "estimate_basis": f"本地常见食物库：{entry['name']}",
        "portion_text": portion_text or "",
        "portion_assumed": assumed,
        "portion_grams": portion_grams,
        "matched_food": entry["name"],
    }


def _parse_ai_number(value, field: str, minimum: float = 0.0, maximum: float = 5000.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"AI 估算缺少有效的 {field}")
    if not math.isfinite(number) or number < minimum or number > maximum:
        raise ValueError(f"AI 估算的 {field} 超出合理范围")
    return number


def estimate_food_with_ai(
    food_name: str,
    portion_text: str | None,
    api_key: str,
    quantity_g: float | None = None,
) -> dict:
    """让用户自己的 DeepSeek Key 对未收录食物做结构化营养估算。

    只返回估算结果，不落库。调用方必须展示 confidence、区间和
    “不是秤量值”的提示，不能把估算包装成精确值。
    """
    if not api_key or not api_key.strip():
        raise RuntimeError("未提供 DeepSeek API Key，无法做 AI 估算")

    portion_hint = str(portion_text or "").strip()
    if quantity_g is not None:
        portion_hint = (
            f"{portion_hint}；用户给出的重量约 {float(quantity_g):g}g"
            if portion_hint
            else f"用户给出的重量约 {float(quantity_g):g}g"
        )
    if not portion_hint:
        portion_hint = "用户没有说明份量，请按中国大学生常见的一人份估算，并标记 portion_assumed=true"

    system_prompt = (
        "你是严谨的中国食物营养估算器。只输出一个 JSON 对象，不要 markdown，不要解释。"
        "根据食物名称、做法和用户口述份量，给出整份食物的估算。"
        "必须遵守：1) 不能声称精确，必须给置信度和热量区间；"
        "2) 用户给了克数或碗/份/个等份量时优先使用；没有份量时按常见一人份估算并标记；"
        "3) 热量、蛋白质、碳水、脂肪之间的能量关系大致符合 4/4/9 kcal/g；"
        "4) 中餐菜名按常见食堂/外卖做法估算，油炸、红烧、奶茶等不要低估；"
        "5) grams 是这份食物的可食重量。"
        "JSON 字段：food_name, serving_description, grams, kcal, protein_g, carb_g, fat_g,"
        " confidence(low|medium|high), kcal_low, kcal_high, portion_assumed(bool), basis(一句依据)。"
    )
    user_prompt = (
        f"食物：{food_name}\n份量描述：{portion_hint}\n"
        "请给出整份的估算，不要按每 100g 输出。"
    )
    client = get_client(api_key).with_options(timeout=30.0, max_retries=1)
    response = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.1,
        max_tokens=500,
        response_format={"type": "json_object"},
    )
    content = response.choices[0].message.content or ""
    content = re.sub(r"```(?:json)?", "", content).replace("```", "").strip()
    start, end = content.find("{"), content.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("AI 没有返回可解析的营养估算")
    data = json.loads(content[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("AI 营养估算格式不正确")

    kcal = _parse_ai_number(data.get("kcal"), "热量", 1, 5000)
    protein = _parse_ai_number(data.get("protein_g"), "蛋白质", 0, 300)
    carb = _parse_ai_number(data.get("carb_g"), "碳水", 0, 300)
    fat = _parse_ai_number(data.get("fat_g"), "脂肪", 0, 300)
    grams = _parse_ai_number(data.get("grams", quantity_g), "重量", 1, 3000)
    if quantity_g is not None:
        grams = max(1.0, min(3000.0, float(quantity_g)))

    confidence = str(data.get("confidence") or "medium").lower()
    if confidence not in {"low", "medium", "high"}:
        confidence = "medium"
    low, high = _estimate_range(kcal, data.get("kcal_low"), data.get("kcal_high"))
    assumed = (quantity_g is None and not portion_text) or bool(
        data.get("portion_assumed", False)
    )
    if assumed:
        # 没有份量时不允许标“高置信度”，并把区间放宽到至少 ±20%。
        if confidence == "high":
            confidence = "medium"
        low = min(low, int(round(kcal * 0.8)))
        high = max(high, int(round(kcal * 1.2)))
    serving = str(data.get("serving_description") or f"约 {grams:g}g").strip()[:60]
    basis = str(data.get("basis") or "按食物名称和常见做法估算").strip()[:160]

    macros_kcal = protein * 4 + carb * 4 + fat * 9
    if macros_kcal > 0 and abs(macros_kcal - kcal) / max(kcal, 1) > 0.45:
        # 明显不自洽时以三大营养素反推热量，避免出现“500 kcal 但宏量只有 200 kcal”。
        kcal = macros_kcal
        low, high = _estimate_range(kcal, low, high)

    total = {
        "kcal": int(round(kcal)),
        "protein_g": round(protein, 1),
        "carb_g": round(carb, 1),
        "fat_g": round(fat, 1),
    }
    category, flags = _infer_food_category(food_name)
    protein_level, sodium_level, veg_level = _derive_meal_levels(
        total, {"category": category, "flags": flags}
    )
    confidence_label = {"low": "低", "medium": "中", "high": "高"}[confidence]
    note = (
        f"本地食物库没有「{food_name}」，已用 DeepSeek 按「{serving}」估算："
        f"约 {total['kcal']} kcal（{low}–{high}），置信度{confidence_label}。"
        f"这是 AI 估算，不是秤量值；知道实际克数可以在记录里改。"
    )
    if assumed:
        if portion_text:
            note += (
                f" 你说的「{portion_text}」没有标准克数，我按常见一人份换算；"
                "补充具体克数会更准。"
            )
        else:
            note += " 这次没给份量，我按常见一人份估算；说“一碗/150g”可以更准。"

    return {
        **total,
        "protein_level": protein_level,
        "sodium": sodium_level,
        "veg": veg_level,
        "iron": "medium" if protein_level >= 1 else "low",
        "calcium": "low",
        "zinc": "medium" if protein_level >= 1 else "low",
        "estimate_source": "ai",
        "estimate_confidence": confidence,
        "estimate_low_kcal": low,
        "estimate_high_kcal": high,
        "estimate_note": note,
        "estimate_basis": basis,
        "serving_description": serving,
        "grams": round(grams, 1),
        "portion_text": portion_text or "",
        "portion_assumed": assumed,
        "portion_grams": round(grams, 1),
        "matched_food": None,
    }


def resolve_food_nutrition(
    food_name: str,
    portion_text: str | None,
    api_key: str | None,
    explicit_quantity_g: float | None = None,
) -> tuple[dict | None, dict]:
    """按“本地表 → 本地食物库 → DeepSeek 估算”的顺序解析营养。

    返回 ``(nutrition, meta)``。无法可靠估算时 nutrition 为 None，
    meta 里带 needs_input=true，调用方不得写入数据库。
    """
    portion_text = str(portion_text or "").strip()[:60]
    table_nutrition, matched = lookup_food_match(food_name)
    manual_grams = None
    manual_entry = match_manual_food(food_name)
    if manual_entry:
        manual_grams = parse_portion_grams(
            portion_text, manual_entry.get("portion_g")
        )
    if explicit_quantity_g is not None:
        manual_grams = float(explicit_quantity_g)

    # 有明确份量时，优先用按每 100g 记录的本地食物库，避免“半份/一碗”被忽略。
    if manual_entry is not None and manual_grams is not None:
        nutrition = estimate_food_from_manual_db(
            food_name, portion_text, explicit_quantity_g
        )
        if nutrition:
            return nutrition, {
                "estimate_source": nutrition["estimate_source"],
                "needs_input": False,
            }

    # 用户说了份量但本地库解析不了（例如“一锅”“一电饭煲”），
    # 不能退回“常见份量”假装准确，交给 AI 结合原话估算。
    if portion_text and manual_grams is None and api_key:
        try:
            nutrition = estimate_food_with_ai(
                food_name, portion_text, api_key, explicit_quantity_g
            )
            return nutrition, {"estimate_source": "ai", "needs_input": False}
        except Exception as exc:  # noqa: BLE001
            print(f"  [AI 营养估算失败] {food_name}: {type(exc).__name__}: {exc}")
            return None, {
                "needs_input": True,
                "estimate_source": "none",
                "message": (
                    f"你说的是「{portion_text}」，本地库算不准，AI 估算也暂时失败了。"
                    "可以换成克数（例如 450g），或用手动记一餐填写每 100g 营养。"
                ),
            }

    if portion_text and manual_grams is None:
        return None, {
            "needs_input": True,
            "estimate_source": "none",
            "message": (
                f"你说的是「{portion_text}」，没有 Key 时算不准。"
                "请换成克数（例如 150g），或用手动记一餐填写每 100g 营养。"
            ),
        }

    if manual_entry is not None and matched is None:
        nutrition = estimate_food_from_manual_db(
            food_name, portion_text, explicit_quantity_g
        )
        if nutrition:
            return nutrition, {
                "estimate_source": nutrition["estimate_source"],
                "needs_input": False,
            }

    if matched is not None:
        low, high = _estimate_range(
            table_nutrition["kcal"],
            table_nutrition["kcal"] * 0.8,
            table_nutrition["kcal"] * 1.2,
        )
        nutrition = {
            **table_nutrition,
            "estimate_source": "local",
            "estimate_confidence": "medium",
            "estimate_low_kcal": low,
            "estimate_high_kcal": high,
            "estimate_note": (
                f"按常见菜品「{matched}」的常见份量估算：约 {table_nutrition['kcal']} kcal"
                f"（{low}–{high}）。{AI_ESTIMATE_DISCLAIMER}"
            ),
            "estimate_basis": f"本地菜品表：{matched}",
            "portion_text": portion_text,
            "portion_assumed": True,
            "portion_grams": None,
            "matched_food": matched,
        }
        return nutrition, {"estimate_source": "local", "needs_input": False}

    if not api_key or not api_key.strip():
        return None, {
            "needs_input": True,
            "estimate_source": "none",
            "message": (
                "本地食物库没有这道菜。请补充份量（例如一碗、一份、150g），"
                "或用手动记一餐填写每 100g 营养。"
            ),
        }

    try:
        nutrition = estimate_food_with_ai(
            food_name, portion_text, api_key, explicit_quantity_g
        )
        return nutrition, {"estimate_source": "ai", "needs_input": False}
    except Exception as exc:  # noqa: BLE001 - 估算失败必须降级，不能写假数据
        print(f"  [AI 营养估算失败] {food_name}: {type(exc).__name__}: {exc}")
        return None, {
            "needs_input": True,
            "estimate_source": "none",
            "message": (
                f"「{food_name}」本地食物库没有，AI 估算也暂时失败了。"
                "请补充份量（例如一碗、一份、150g），或用手动记一餐填写每 100g 营养。"
            ),
        }


def build_micronutrient_status(
    meal_rows: list[sqlite3.Row], budget: sqlite3.Row
) -> dict:
    """按食物品类等级估算今日铁/钙/锌摄入，并和身体档案目标比较。"""
    nutrient_keys = ("iron", "calcium", "zinc")
    totals = {key: 0.0 for key in nutrient_keys}
    level_counts = {
        key: {"high": 0, "medium": 0, "low": 0} for key in nutrient_keys
    }

    for row in meal_rows:
        nutrition = lookup_food(row["food_name"] or "")
        for key in nutrient_keys:
            level = nutrition.get(key, "low")
            if level not in level_counts[key]:
                level = "low"
            level_counts[key][level] += 1
            totals[key] += MICRONUTRIENT_LEVEL_MG[key][level]

    result = {}
    targets_set = True
    for key in nutrient_keys:
        raw_target = budget[f"{key}_target_mg"]
        target = float(raw_target) if raw_target is not None else None
        intake = round_half_up(totals[key], digits=2)

        if target is None:
            targets_set = False
            gap = None
            status = "未设置目标"
        else:
            gap = round_half_up(target - intake, digits=2)
            ratio = intake / target if target > 0 else 0.0
            if ratio >= 0.9:
                status = "充足"
            elif ratio >= 0.6:
                status = "偏低"
            else:
                status = "偏少"

        result[f"{key}_mg"] = intake
        result[f"{key}_target_mg"] = target
        result[f"{key}_gap_mg"] = gap
        result[f"{key}_status"] = status

    result["level_counts"] = level_counts
    result["meal_count"] = len(meal_rows)
    result["targets_set"] = targets_set
    result["is_estimate"] = True
    result["estimate_note"] = "根据食物品类等级粗略估算，不替代医学检测。"
    return result


def handle_record_meal(
    arguments: dict, user_id: str, api_key: str | None = None
) -> dict:
    food_name = arguments.get("food_name")
    if not isinstance(food_name, str) or not food_name.strip():
        return {"status": "error", "error": "food_name 不能为空"}
    food_name = food_name.strip()

    portion_text = arguments.get("portion_text")
    if portion_text is not None:
        portion_text = str(portion_text).strip()[:60] or None

    amount_yuan = None
    raw_amount = arguments.get("amount_yuan")
    if raw_amount is not None:
        try:
            amount_yuan = float(raw_amount)
        except (TypeError, ValueError):
            return {"status": "error", "error": "amount_yuan 必须是数字"}
        if amount_yuan < 0:
            return {"status": "error", "error": "amount_yuan 不能为负数"}

    meal_type = arguments.get("meal_type")
    if meal_type is not None:
        meal_type = str(meal_type).strip() or None

    nutrition, estimate_meta = resolve_food_nutrition(
        food_name, portion_text, api_key
    )
    if nutrition is None:
        return {
            "status": "needs_input",
            "needs_input": True,
            "food_name": food_name,
            "portion_text": portion_text,
            "message": estimate_meta.get(
                "message", "无法可靠估算这份食物，请补充份量或手动录入。"
            ),
        }

    matched_food = nutrition.get("matched_food")
    kcal_est = nutrition["kcal"]
    logged_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    print(
        f"  [营养估算] {food_name} -> {kcal_est} kcal，"
        f"蛋白质={nutrition['protein_g']}g，碳水={nutrition['carb_g']}g，"
        f"脂肪={nutrition['fat_g']}g，来源={nutrition.get('estimate_source')}，"
        f"置信度={nutrition.get('estimate_confidence')}，"
        f"区间={nutrition.get('estimate_low_kcal')}-{nutrition.get('estimate_high_kcal')}"
    )

    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO meal_logs
                    (user_id, food_name, amount_yuan, meal_type, kcal_estimate,
                     logged_at, protein_level, sodium_level, veg_level,
                     protein_g, carb_g, fat_g, estimate_source,
                     estimate_confidence, estimate_low_kcal, estimate_high_kcal,
                     estimate_note, portion_text, quantity_g)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    food_name,
                    amount_yuan,
                    meal_type,
                    kcal_est,
                    logged_at,
                    nutrition["protein_level"],
                    nutrition["sodium"],
                    nutrition["veg"],
                    nutrition["protein_g"],
                    nutrition["carb_g"],
                    nutrition["fat_g"],
                    nutrition.get("estimate_source", "local"),
                    nutrition.get("estimate_confidence"),
                    nutrition.get("estimate_low_kcal"),
                    nutrition.get("estimate_high_kcal"),
                    nutrition.get("estimate_note"),
                    portion_text,
                    nutrition.get("portion_grams"),
                ),
            )
            meal_id = cursor.lastrowid
            ensure_budget_row(conn, user_id)
            month_spent = sync_month_spent(conn, user_id)

            # 如果今天有一笔同名、同餐次的待吃计划，记录实际饮食时自动核销。
            matched_plan_id = None
            planned = conn.execute(
                """
                SELECT id
                FROM meal_plans
                WHERE user_id = ?
                  AND planned_date = ?
                  AND status = 'pending'
                  AND food_name = ?
                  AND (? IS NULL OR meal_type IS NULL OR meal_type = ?)
                ORDER BY id
                LIMIT 1
                """,
                (
                    user_id,
                    date.today().isoformat(),
                    food_name,
                    meal_type,
                    meal_type,
                ),
            ).fetchone()
            if planned:
                matched_plan_id = planned["id"]
                conn.execute(
                    "UPDATE meal_plans SET status = 'eaten' WHERE id = ?",
                    (matched_plan_id,),
                )
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"写入数据库失败: {exc}"}

    print(f"  [数据库] 已插入 meal_logs，id={meal_id}，本月累计 {month_spent} 元")
    if matched_plan_id is not None:
        print(f"  [计划] 已核销待吃计划 id={matched_plan_id}")

    result = {
        "status": "ok",
        "message": "已存入数据库",
        "id": meal_id,
        "user_id": user_id,
        "food_name": food_name,
        "amount_yuan": amount_yuan,
        "meal_type": meal_type,
        "kcal_est": kcal_est,
        "protein_g": nutrition["protein_g"],
        "carb_g": nutrition["carb_g"],
        "fat_g": nutrition["fat_g"],
        "protein_level": nutrition["protein_level"],
        "sodium_level": nutrition["sodium"],
        "veg_level": nutrition["veg"],
        "estimate_source": nutrition.get("estimate_source", "local"),
        "estimate_confidence": nutrition.get("estimate_confidence"),
        "estimate_low_kcal": nutrition.get("estimate_low_kcal"),
        "estimate_high_kcal": nutrition.get("estimate_high_kcal"),
        "estimate_note": nutrition.get("estimate_note"),
        "estimate_basis": nutrition.get("estimate_basis"),
        "portion_assumed": nutrition.get("portion_assumed", False),
        "portion_grams": nutrition.get("portion_grams"),
        "portion_text": portion_text,
        "is_ai_estimate": nutrition.get("estimate_source") == "ai",
        "matched_food": matched_food,
        "logged_at": logged_at,
        "month_spent_yuan": month_spent,
    }
    if matched_plan_id is not None:
        result["matched_plan_id"] = matched_plan_id
    return result


def handle_plan_meal(
    arguments: dict, user_id: str, api_key: str | None = None
) -> dict:
    food_name = arguments.get("food_name")
    if not isinstance(food_name, str) or not food_name.strip():
        return {"status": "error", "error": "food_name 不能为空"}
    food_name = food_name.strip()

    portion_text = arguments.get("portion_text")
    if portion_text is not None:
        portion_text = str(portion_text).strip()[:60] or None

    amount_yuan = None
    raw_amount = arguments.get("amount_yuan")
    if raw_amount is not None:
        try:
            amount_yuan = float(raw_amount)
        except (TypeError, ValueError):
            return {"status": "error", "error": "amount_yuan 必须是数字"}
        if amount_yuan < 0:
            return {"status": "error", "error": "amount_yuan 不能为负数"}
        amount_yuan = round(amount_yuan, 2)

    meal_type = arguments.get("meal_type")
    if meal_type is not None:
        meal_type = str(meal_type).strip() or None

    raw_date = arguments.get("planned_date")
    if raw_date is None or str(raw_date).strip() == "":
        planned_date = date.today().isoformat()
    else:
        try:
            planned_date = datetime.strptime(
                str(raw_date).strip(), "%Y-%m-%d"
            ).date().isoformat()
        except ValueError:
            return {
                "status": "error",
                "error": "planned_date 格式必须是 YYYY-MM-DD",
            }

    nutrition, estimate_meta = resolve_food_nutrition(
        food_name, portion_text, api_key
    )
    if nutrition is None:
        return {
            "status": "needs_input",
            "needs_input": True,
            "food_name": food_name,
            "portion_text": portion_text,
            "message": estimate_meta.get(
                "message", "无法可靠估算这份食物，请补充份量或手动录入。"
            ),
        }
    matched_food = nutrition.get("matched_food")
    kcal_est = nutrition["kcal"]
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO meal_plans
                    (user_id, food_name, amount_yuan, meal_type,
                     kcal_estimate, planned_date, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    user_id,
                    food_name,
                    amount_yuan,
                    meal_type,
                    kcal_est,
                    planned_date,
                    created_at,
                ),
            )
            plan_id = cursor.lastrowid
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"写入餐食计划失败: {exc}"}

    print(
        f"  [计划] 已插入 meal_plans，id={plan_id}："
        f"{planned_date} {meal_type or '未指定餐次'} {food_name}，"
        f"{amount_yuan if amount_yuan is not None else '未填'} 元，{kcal_est} kcal"
    )

    return {
        "status": "ok",
        "message": "餐食计划已记录",
        "id": plan_id,
        "food_name": food_name,
        "amount_yuan": amount_yuan,
        "meal_type": meal_type,
        "kcal_est": kcal_est,
        "estimate_source": nutrition.get("estimate_source", "local"),
        "estimate_confidence": nutrition.get("estimate_confidence"),
        "estimate_low_kcal": nutrition.get("estimate_low_kcal"),
        "estimate_high_kcal": nutrition.get("estimate_high_kcal"),
        "estimate_note": nutrition.get("estimate_note"),
        "portion_assumed": nutrition.get("portion_assumed", False),
        "portion_text": portion_text,
        "is_ai_estimate": nutrition.get("estimate_source") == "ai",
        "matched_food": matched_food,
        "planned_date": planned_date,
        "plan_status": "pending",
        "created_at": created_at,
    }


def handle_log_diary(arguments: dict, user_id: str) -> dict:
    content = arguments.get("content")
    if not isinstance(content, str) or not content.strip():
        return {"status": "error", "error": "content 不能为空"}
    content = content.strip()

    mood_tag = arguments.get("mood_tag")
    mood_tag = str(mood_tag).strip() if mood_tag else "平常"

    related_food = arguments.get("related_food")
    if related_food is not None:
        related_food = str(related_food).strip() or None

    photo_id = arguments.get("photo_id")
    try:
        photo_id = int(photo_id) if photo_id is not None else None
    except (TypeError, ValueError):
        photo_id = None

    logged_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    related_meal_id = None

    try:
        with closing(connect_db()) as conn, conn:
            if related_food:
                meal = conn.execute(
                    """
                    SELECT id
                    FROM meal_logs
                    WHERE user_id = ?
                      AND (food_name = ? OR food_name LIKE ?)
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (user_id, related_food, f"%{related_food}%"),
                ).fetchone()
                if meal:
                    related_meal_id = meal["id"]

            cursor = conn.execute(
                """
                INSERT INTO diary_logs
                    (user_id, content, mood_tag, related_meal_id, photo_id,
                     logged_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, content, mood_tag, related_meal_id, photo_id,
                 logged_at),
            )
            diary_id = cursor.lastrowid
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"写入情绪日记失败: {exc}"}

    print(
        f"  [日记] 已插入 diary_logs，id={diary_id}，"
        f"情绪={mood_tag}，关联饮食 id={related_meal_id}"
    )

    return {
        "status": "ok",
        "message": "情绪日记已记录",
        "id": diary_id,
        "content": content,
        "mood_tag": mood_tag,
        "related_meal_id": related_meal_id,
        "photo_id": photo_id,
        "logged_at": logged_at,
    }


def handle_record_expense(arguments: dict) -> dict:
    raw_amount = arguments.get("amount_yuan")
    if raw_amount is None:
        return {"status": "error", "error": "amount_yuan 不能为空"}

    try:
        amount_yuan = float(raw_amount)
    except (TypeError, ValueError):
        return {"status": "error", "error": "amount_yuan 必须是数字"}

    if amount_yuan < 0:
        return {"status": "error", "error": "amount_yuan 不能为负数"}

    category = arguments.get("category")
    category = str(category).strip() if category else "其他"

    print("  [数据库] 非餐饮开销暂为模拟记录，不参与今日饮食汇总")
    return {
        "status": "ok",
        "message": "已记录（模拟，未写入数据库）",
        "recorded": {
            "amount_yuan": amount_yuan,
            "category": category,
        },
    }


def normalize_goal_mode(value) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in GOAL_MODES else "fat_loss"


def compute_goal_targets(eer_kcal: float, gender: str, goal_mode: str) -> tuple[int, float, float, float]:
    """按目标模式把 EER 换算成每日热量和三大营养素比例。"""
    mode = normalize_goal_mode(goal_mode)
    raw_target = float(eer_kcal) + GOAL_KCAL_ADJUST[mode]
    if mode == "fat_loss":
        raw_target = max(float(MIN_CUT_KCAL.get(gender, 1000)), raw_target)
    target = int(round_half_up(raw_target, digits=0))
    protein_ratio, fat_ratio, carb_ratio = GOAL_MACRO_RATIOS[mode]
    return target, protein_ratio, fat_ratio, carb_ratio


def handle_set_body_profile(arguments: dict, user_id: str) -> dict:
    gender_raw = arguments.get("gender")
    if not isinstance(gender_raw, str):
        return {"status": "error", "error": "gender 必须为 male 或 female"}
    gender = gender_raw.strip().lower()
    if gender not in BASE_EER_KCAL:
        return {"status": "error", "error": "gender 必须为 male 或 female"}

    try:
        weight_kg = float(arguments.get("weight_kg"))
        height_cm = float(arguments.get("height_cm"))
    except (TypeError, ValueError):
        return {
            "status": "error",
            "error": "weight_kg 和 height_cm 必须是数字",
        }
    if not 25 <= weight_kg <= 300:
        return {"status": "error", "error": "weight_kg 需在 25-300 kg 之间"}
    if not 100 <= height_cm <= 250:
        return {"status": "error", "error": "height_cm 需在 100-250 cm 之间"}

    age_raw = arguments.get("age")
    if isinstance(age_raw, bool):
        return {"status": "error", "error": "age 必须是整数"}
    try:
        age_value = float(age_raw)
    except (TypeError, ValueError):
        return {"status": "error", "error": "age 必须是整数"}
    if not age_value.is_integer():
        return {"status": "error", "error": "age 必须是整数"}
    age = int(age_value)
    if not 18 <= age <= 100:
        return {"status": "error", "error": "age 需在 18-100 岁之间"}

    activity_raw = arguments.get("activity_level")
    activity_level_assumed = False
    if activity_raw is None:
        activity_level = "sedentary"
        activity_level_assumed = True
    else:
        if not isinstance(activity_raw, str):
            return {
                "status": "error",
                "error": "activity_level 必须是 sedentary/light/moderate/active",
            }
        activity_level = activity_raw.strip().lower()
        if activity_level not in ACTIVITY_FACTORS:
            return {
                "status": "error",
                "error": "activity_level 必须是 sedentary/light/moderate/active",
            }

    activity_factor = ACTIVITY_FACTORS[activity_level]
    eer_kcal = int(
        round_half_up(BASE_EER_KCAL[gender] * activity_factor, digits=0)
    )

    try:
        with closing(connect_db()) as conn:
            ensure_budget_row(conn, user_id)
            existing_budget = fetch_budget(conn, user_id)
        requested_goal_mode = arguments.get("goal_mode")
        goal_mode = normalize_goal_mode(
            requested_goal_mode
            if requested_goal_mode is not None
            else existing_budget["goal_mode"]
        )
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"读取目标模式失败: {exc}"}

    daily_kcal_target, protein_ratio, fat_ratio, carb_ratio = (
        compute_goal_targets(eer_kcal, gender, goal_mode)
    )
    minimum_kcal = MIN_CUT_KCAL[gender]
    minimum_kcal_applied = (
        goal_mode == "fat_loss"
        and eer_kcal - CUT_KCAL_DEFICIT < minimum_kcal
    )

    protein_target_g = calculate_macro_grams(
        daily_kcal_target, protein_ratio, 4
    )
    fat_target_g = calculate_macro_grams(daily_kcal_target, fat_ratio, 9)
    carb_target_g = calculate_macro_grams(daily_kcal_target, carb_ratio, 4)
    micronutrient_targets = MICRONUTRIENT_TARGETS[gender]
    iron_target_mg = micronutrient_targets["iron"]
    calcium_target_mg = micronutrient_targets["calcium"]
    zinc_target_mg = micronutrient_targets["zinc"]
    bmi = round_half_up(weight_kg / ((height_cm / 100) ** 2), digits=1)

    try:
        with closing(connect_db()) as conn, conn:
            ensure_budget_row(conn, user_id)
            conn.execute(
                """
                UPDATE budgets
                SET gender = ?, weight_kg = ?, height_cm = ?, age = ?,
                    activity_level = ?, eer_kcal = ?, daily_kcal_target = ?,
                    goal_mode = ?,
                    protein_target_g = ?, fat_target_g = ?, carb_target_g = ?,
                    iron_target_mg = ?, calcium_target_mg = ?, zinc_target_mg = ?
                WHERE user_id = ?
                """,
                (
                    gender,
                    weight_kg,
                    height_cm,
                    age,
                    activity_level,
                    eer_kcal,
                    daily_kcal_target,
                    goal_mode,
                    protein_target_g,
                    fat_target_g,
                    carb_target_g,
                    iron_target_mg,
                    calcium_target_mg,
                    zinc_target_mg,
                    user_id,
                ),
            )
            budget = fetch_budget(conn, user_id)
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"保存身体档案失败: {exc}"}

    print(
        f"  [身体档案] 性别={gender}，体重={weight_kg}kg，身高={height_cm}cm，"
        f"年龄={age}，活动={activity_level}"
    )
    print(
        f"  [营养目标] EER={budget['eer_kcal']} kcal，"
        f"{GOAL_MODES[goal_mode]}目标={budget['daily_kcal_target']} kcal，"
        f"蛋白质={budget['protein_target_g']}g，脂肪={budget['fat_target_g']}g，"
        f"碳水={budget['carb_target_g']}g，铁={budget['iron_target_mg']}mg，"
        f"钙={budget['calcium_target_mg']}mg，锌={budget['zinc_target_mg']}mg，"
        f"BMI={bmi}"
    )

    return {
        "status": "ok",
        "message": "身体档案与营养目标已保存",
        "user_id": user_id,
        "profile": {
            "gender": budget["gender"],
            "weight_kg": budget["weight_kg"],
            "height_cm": budget["height_cm"],
            "age": budget["age"],
            "activity_level": budget["activity_level"],
        },
        "bmi": bmi,
        "activity_level_assumed": activity_level_assumed,
        "eer_kcal": budget["eer_kcal"],
        "goal_mode": goal_mode,
        "goal_label": GOAL_MODES[goal_mode],
        "daily_kcal_target": budget["daily_kcal_target"],
        "protein_target_g": budget["protein_target_g"],
        "fat_target_g": budget["fat_target_g"],
        "carb_target_g": budget["carb_target_g"],
        "iron_target_mg": budget["iron_target_mg"],
        "calcium_target_mg": budget["calcium_target_mg"],
        "zinc_target_mg": budget["zinc_target_mg"],
        "calculation": {
            "activity_factor": activity_factor,
            "goal_mode": goal_mode,
            "energy_adjustment_kcal": GOAL_KCAL_ADJUST[goal_mode],
            "minimum_kcal": minimum_kcal,
            "minimum_kcal_applied": minimum_kcal_applied,
            "protein_energy_ratio": protein_ratio,
            "fat_energy_ratio": fat_ratio,
            "carb_energy_ratio": carb_ratio,
            "sources": [
                "《中国居民膳食指南（2022）》",
                "《中国居民膳食营养素参考摄入量（2023版）》",
                "《成人肥胖食养指南（2024年版）》",
            ],
        },
    }


def handle_set_budget(arguments: dict, user_id: str) -> dict:
    monthly_raw = arguments.get("monthly_food_budget")
    daily_budget_raw = arguments.get("daily_food_budget")
    daily_raw = arguments.get("daily_kcal_target")

    if monthly_raw is None and daily_budget_raw is None and daily_raw is None:
        return {
            "status": "error",
            "error": (
                "至少提供 daily_food_budget、monthly_food_budget "
                "或 daily_kcal_target 之一"
            ),
        }

    updates = []
    values = []

    goal_mode = "fat_loss"
    if daily_raw is not None:
        try:
            with closing(connect_db()) as conn:
                ensure_budget_row(conn, user_id)
                goal_mode = normalize_goal_mode(
                    fetch_budget(conn, user_id)["goal_mode"]
                )
        except sqlite3.Error as exc:
            print(f"  [数据库错误] {exc}")
            return {"status": "error", "message": f"读取目标模式失败: {exc}"}

    if monthly_raw is not None:
        try:
            monthly = float(monthly_raw)
        except (TypeError, ValueError):
            return {"status": "error", "error": "monthly_food_budget 必须是数字"}
        if monthly <= 0:
            return {"status": "error", "error": "monthly_food_budget 必须大于 0"}
        updates.append("monthly_food_budget = ?")
        values.append(round(monthly, 2))

    if daily_budget_raw is not None:
        try:
            daily_budget = float(daily_budget_raw)
        except (TypeError, ValueError):
            return {"status": "error", "error": "daily_food_budget 必须是数字"}
        if daily_budget <= 0:
            return {"status": "error", "error": "daily_food_budget 必须大于 0"}
        updates.append("daily_food_budget = ?")
        values.append(round(daily_budget, 2))

    if daily_raw is not None:
        try:
            daily = int(float(daily_raw))
        except (TypeError, ValueError):
            return {"status": "error", "error": "daily_kcal_target 必须是数字"}
        if daily <= 0:
            return {"status": "error", "error": "daily_kcal_target 必须大于 0"}
        updates.extend(
            [
                "daily_kcal_target = ?",
                "protein_target_g = ?",
                "fat_target_g = ?",
                "carb_target_g = ?",
            ]
        )
        protein_ratio, fat_ratio, carb_ratio = GOAL_MACRO_RATIOS[goal_mode]
        values.extend(
            [
                daily,
                calculate_macro_grams(daily, protein_ratio, 4),
                calculate_macro_grams(daily, fat_ratio, 9),
                calculate_macro_grams(daily, carb_ratio, 4),
            ]
        )

    try:
        with closing(connect_db()) as conn, conn:
            ensure_budget_row(conn, user_id)
            conn.execute(
                f"UPDATE budgets SET {', '.join(updates)} WHERE user_id = ?",
                (*values, user_id),
            )
            sync_month_spent(conn, user_id)
            budget = fetch_budget(conn, user_id)
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"更新预算失败: {exc}"}

    today = date.today()
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    monthly_budget = round(float(budget["monthly_food_budget"]), 2)
    daily_budget_set = (
        budget["daily_food_budget"] is not None
        and float(budget["daily_food_budget"]) > 0
    )
    effective_daily_budget = (
        round(float(budget["daily_food_budget"]), 2)
        if daily_budget_set
        else round(monthly_budget / days_in_month, 2)
    )
    print(
        f"  [预算] 月预算={monthly_budget} 元，"
        f"每日餐饮预算={effective_daily_budget} 元"
        f"（{'用户设置' if daily_budget_set else '按月均摊'}），"
        f"每日热量目标={budget['daily_kcal_target']} kcal"
    )
    return {
        "status": "ok",
        "message": "预算设置成功",
        "user_id": user_id,
        "daily_food_budget": effective_daily_budget,
        "daily_food_budget_set": daily_budget_set,
        "daily_budget_source": "daily" if daily_budget_set else "monthly_average",
        "monthly_food_budget": monthly_budget,
        "daily_kcal_target": budget["daily_kcal_target"],
        "protein_target_g": budget["protein_target_g"],
        "fat_target_g": budget["fat_target_g"],
        "carb_target_g": budget["carb_target_g"],
        "month_spent_yuan": budget["month_spent"],
    }


def build_goal_suggestion(user_id: str) -> dict:
    """按身体档案和近 7 天记录，给出热量目标与每日餐饮预算建议。

    只读数据库，不调用大模型；建议值仅供参考，用户仍可手动微调。
    """
    user_id = (user_id or "default").strip() or "default"
    today = date.today()
    start = (today - timedelta(days=6)).isoformat()

    try:
        with closing(connect_db()) as conn:
            budget = fetch_budget(conn, user_id)
            rows = conn.execute(
                """
                SELECT substr(logged_at, 1, 10) AS day,
                       SUM(kcal_estimate) AS kcal,
                       SUM(COALESCE(amount_yuan, 0)) AS spend,
                       COUNT(*) AS meals
                FROM meal_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) >= ?
                GROUP BY day
                ORDER BY day
                """,
                (user_id, start),
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"读取建议数据失败: {exc}"}

    current_kcal = int(round(float(budget["daily_kcal_target"] or 0)))
    eer = float(budget["eer_kcal"] or 0)
    gender = (budget["gender"] or "female").strip().lower()
    min_kcal = MIN_CUT_KCAL.get(gender, MIN_CUT_KCAL["female"])
    kcal_floor = int(max(min_kcal, 1000))
    kcal_ceiling = int(max(eer or 2400, current_kcal, kcal_floor + 100))
    default_kcal = int(max(min_kcal, (eer or 2000) - CUT_KCAL_DEFICIT))

    days = [row for row in rows if row["kcal"] is not None]
    avg_kcal = (
        round(sum(float(row["kcal"]) for row in days) / len(days)) if days else 0
    )
    suggested_kcal = current_kcal or default_kcal
    if days and avg_kcal > suggested_kcal + 150:
        suggested_kcal = max(kcal_floor, suggested_kcal - 100)
        kcal_reason = (
            f"近 {len(days)} 天平均 {avg_kcal} kcal，比当前目标高，"
            "先把目标下调 100 kcal。"
        )
    elif len(days) >= 3 and avg_kcal < suggested_kcal - 250:
        suggested_kcal = min(kcal_ceiling, suggested_kcal + 100)
        kcal_reason = (
            f"近 {len(days)} 天平均只有 {avg_kcal} kcal，吃得偏少，"
            "上调 100 kcal 更稳，别把身体饿到反弹。"
        )
    elif days:
        kcal_reason = (
            f"近 {len(days)} 天平均 {avg_kcal} kcal，和当前目标差不多，保持就好。"
        )
    else:
        kcal_reason = "记录还不够，先按身体档案的推荐值来。"

    current_budget, _, _ = resolve_daily_food_budget(budget, today)
    spend_days = [
        float(row["spend"])
        for row in rows
        if row["meals"] and float(row["spend"] or 0) > 0
    ]
    if spend_days:
        avg_spend = sum(spend_days) / len(spend_days)
        suggested_budget = max(5.0, round(avg_spend / 5) * 5.0)
        budget_reason = (
            f"近 {len(spend_days)} 天有记账，平均每天花 {avg_spend:.0f} 元，"
            "按这个数留预算更贴合实际。"
        )
    else:
        suggested_budget = round(current_budget, 2)
        budget_reason = "还没有金额记录，先沿用当前预算。"

    return {
        "status": "ok",
        "user_id": user_id,
        "based_on_days": len(days),
        "current_kcal": current_kcal,
        "suggested_kcal": int(suggested_kcal),
        "kcal_range": {"min": kcal_floor, "max": int(max(kcal_ceiling, 3000))},
        "kcal_reason": kcal_reason,
        "current_budget": round(current_budget, 2),
        "suggested_budget": round(suggested_budget, 2),
        "budget_range": {"min": 5, "max": 300},
        "budget_reason": budget_reason,
        "note": "建议按身体档案和近 7 天记录估算，可随时手动微调。",
    }


def handle_today_summary(user_id: str) -> dict:
    today = date.today()
    today_str = today.isoformat()

    try:
        with closing(connect_db()) as conn, conn:
            rows = conn.execute(
                """
                SELECT id, food_name, amount_yuan, meal_type, kcal_estimate,
                       protein_level, sodium_level, veg_level,
                       protein_g, carb_g, fat_g, logged_at
                FROM meal_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) = ?
                ORDER BY id
                """,
                (user_id, today_str),
            ).fetchall()
            plan_rows = conn.execute(
                """
                SELECT id, food_name, amount_yuan, meal_type, kcal_estimate,
                       planned_date, status
                FROM meal_plans
                WHERE user_id = ? AND planned_date = ? AND status = 'pending'
                ORDER BY id
                """,
                (user_id, today_str),
            ).fetchall()
            ensure_budget_row(conn, user_id)
            month_spent = sync_month_spent(conn, user_id)
            budget = fetch_budget(conn, user_id)
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"查询数据库失败: {exc}"}

    meals = [
        {
            "id": row["id"],
            "food_name": row["food_name"],
            "amount_yuan": row["amount_yuan"],
            "meal_type": row["meal_type"],
            "kcal_est": row["kcal_estimate"],
            "protein_g": row["protein_g"],
            "carb_g": row["carb_g"],
            "fat_g": row["fat_g"],
            "protein_level": row["protein_level"],
            "sodium_level": row["sodium_level"],
            "veg_level": row["veg_level"],
            "logged_at": row["logged_at"],
        }
        for row in rows
    ]
    # 每元减脂性价比：以每元蛋白质为主，每元热量作参考。
    for meal in meals:
        amount = float(meal["amount_yuan"] or 0)
        if amount > 0:
            meal["protein_per_yuan"] = round_half_up(
                float(meal["protein_g"] or 0) / amount, 2
            )
            meal["kcal_per_yuan"] = round_half_up(
                float(meal["kcal_est"] or 0) / amount, 2
            )
            meal["value_grade"] = _value_grade(meal["protein_per_yuan"])
        else:
            meal["protein_per_yuan"] = None
            meal["kcal_per_yuan"] = None
            meal["value_grade"] = None

    planned_meals = [
        {
            "id": row["id"],
            "food_name": row["food_name"],
            "amount_yuan": row["amount_yuan"],
            "meal_type": row["meal_type"],
            "kcal_est": row["kcal_estimate"],
            "planned_date": row["planned_date"],
            "status": row["status"],
        }
        for row in plan_rows
    ]

    today_spent = round(sum((row["amount_yuan"] or 0) for row in rows), 2)
    today_kcal = sum(row["kcal_estimate"] for row in rows)
    planned_spend = round(sum((row["amount_yuan"] or 0) for row in plan_rows), 2)
    planned_kcal = sum(row["kcal_estimate"] for row in plan_rows)

    monthly_budget = round(float(budget["monthly_food_budget"]), 2)
    daily_budget_raw = budget["daily_food_budget"]
    daily_food_budget_set = (
        daily_budget_raw is not None and float(daily_budget_raw) > 0
    )
    daily_food_budget = (
        round(float(daily_budget_raw), 2)
        if daily_food_budget_set
        else None
    )
    daily_kcal_target = int(budget["daily_kcal_target"])
    protein_target_g = budget["protein_target_g"]
    fat_target_g = budget["fat_target_g"]
    carb_target_g = budget["carb_target_g"]
    eer_kcal = budget["eer_kcal"]
    body_profile_set = all(
        budget[field] is not None
        for field in ("gender", "weight_kg", "height_cm", "age", "activity_level")
    )
    micronutrients = build_micronutrient_status(rows, budget)
    monthly_remaining = round(monthly_budget - month_spent, 2)
    daily_kcal_remaining = round(daily_kcal_target - today_kcal, 2)

    # 今日三大营养素已吃 / 目标 / 剩余，全部由后端计算。
    eaten_protein = round_half_up(
        sum(float(row["protein_g"] or 0) for row in rows), 1
    )
    eaten_carb = round_half_up(
        sum(float(row["carb_g"] or 0) for row in rows), 1
    )
    eaten_fat = round_half_up(
        sum(float(row["fat_g"] or 0) for row in rows), 1
    )

    priced_meals = [meal for meal in meals if meal["amount_yuan"] and meal["amount_yuan"] > 0]
    priced_spend = round_half_up(
        sum(float(meal["amount_yuan"]) for meal in priced_meals), 2
    )
    priced_protein = round_half_up(
        sum(float(meal["protein_g"] or 0) for meal in priced_meals), 1
    )
    priced_kcal = round_half_up(
        sum(float(meal["kcal_est"] or 0) for meal in priced_meals), 1
    )
    today_protein_per_yuan = (
        round_half_up(priced_protein / priced_spend, 2)
        if priced_spend > 0
        else None
    )
    today_kcal_per_yuan = (
        round_half_up(priced_kcal / priced_spend, 2)
        if priced_spend > 0
        else None
    )
    best_value_meal = (
        max(priced_meals, key=lambda meal: meal["protein_per_yuan"] or 0)
        if priced_meals
        else None
    )
    cost_effectiveness = {
        "today_protein_per_yuan": today_protein_per_yuan,
        "today_kcal_per_yuan": today_kcal_per_yuan,
        "priced_spend_yuan": priced_spend,
        "priced_meal_count": len(priced_meals),
        "best_value_meal": (
            {
                "food_name": best_value_meal["food_name"],
                "amount_yuan": best_value_meal["amount_yuan"],
                "protein_g": best_value_meal["protein_g"],
                "protein_per_yuan": best_value_meal["protein_per_yuan"],
                "kcal_per_yuan": best_value_meal["kcal_per_yuan"],
                "value_grade": best_value_meal["value_grade"],
            }
            if best_value_meal
            else None
        ),
        "definition": "减脂期以每元蛋白质为主要性价比指标，每元热量仅作参考。",
        "note": "只统计填写了金额的餐；没有金额时不计算每元数据。",
    }

    remaining_protein = (
        round_half_up(float(protein_target_g) - eaten_protein, 1)
        if protein_target_g is not None
        else None
    )
    remaining_carb = (
        round_half_up(float(carb_target_g) - eaten_carb, 1)
        if carb_target_g is not None
        else None
    )
    remaining_fat = (
        round_half_up(float(fat_target_g) - eaten_fat, 1)
        if fat_target_g is not None
        else None
    )

    days_in_month = calendar.monthrange(today.year, today.month)[1]
    remaining_days = days_in_month - today.day + 1  # 包含今天
    effective_daily_budget = (
        round(float(daily_food_budget), 2)
        if daily_food_budget_set
        else round(monthly_budget / days_in_month, 2)
    )
    if daily_food_budget_set:
        # 用户明确设置了每日预算时，今日剩余直接按日预算计算。
        daily_allowance = round(effective_daily_budget - today_spent, 2)
        daily_budget_source = "daily"
    else:
        # 兼容旧数据：没有每日预算时，继续按月预算和剩余天数均摊。
        daily_allowance = round(monthly_remaining / remaining_days - today_spent, 2)
        daily_budget_source = "monthly_average"

    # 把今天还没吃的计划也计入后的预测值，全部由后端计算。
    projected_today_spend = round(today_spent + planned_spend, 2)
    projected_today_kcal = today_kcal + planned_kcal
    monthly_remaining_after_plan = round(monthly_remaining - planned_spend, 2)
    daily_allowance_after_plan = round(daily_allowance - planned_spend, 2)
    daily_kcal_remaining_after_plan = round(
        daily_kcal_remaining - planned_kcal, 2
    )

    protein_total = sum(row["protein_level"] for row in rows)
    if protein_total <= 0:
        protein_status = "偏少"
    elif protein_total == 1:
        protein_status = "中等"
    else:
        protein_status = "充足"

    sodium_high_count = sum(1 for row in rows if row["sodium_level"] == 2)
    sodium_status = "偏高" if sodium_high_count >= 2 else "正常"

    veg_total = sum(row["veg_level"] for row in rows)
    veg_status = "没吃到" if veg_total == 0 else "吃到了"

    print(
        f"  [数据库] 今日 {len(rows)} 条记录：花费 {today_spent} 元，"
        f"热量 {today_kcal} kcal；本月花费 {month_spent} 元"
    )
    print(
        f"  [计划] 今日待吃 {len(plan_rows)} 条：计划花费 {planned_spend} 元，"
        f"计划热量 {planned_kcal} kcal；计入计划后共 {projected_today_spend} 元 / "
        f"{projected_today_kcal} kcal"
    )
    print(
        f"  [预算] 每日餐饮预算 {effective_daily_budget} 元"
        f"（{daily_budget_source}），本月剩余 {monthly_remaining} 元，"
        f"剩余 {remaining_days} 天，今日可用余额 {daily_allowance} 元，"
        f"今日剩余热量 {daily_kcal_remaining} kcal"
    )
    print(
        f"  [扣除计划后] 今日可用余额 {daily_allowance_after_plan} 元，"
        f"今日剩余热量 {daily_kcal_remaining_after_plan} kcal"
    )
    print(f"  [营养] 蛋白质:{protein_status} 钠:{sodium_status} 蔬菜:{veg_status}")
    if body_profile_set:
        print(
            f"  [营养目标] 热量 {daily_kcal_target} kcal，"
            f"蛋白质 {protein_target_g}g，脂肪 {fat_target_g}g，"
            f"碳水 {carb_target_g}g"
        )
    print(
        f"  [宏量营养] 已吃：热量 {today_kcal} kcal，"
        f"蛋白质 {eaten_protein}g，碳水 {eaten_carb}g，脂肪 {eaten_fat}g；"
        f"剩余：蛋白质 {remaining_protein}g，碳水 {remaining_carb}g，"
        f"脂肪 {remaining_fat}g"
    )
    print(
        f"  [微量营养] 铁 {micronutrients['iron_mg']}mg"
        f"（{micronutrients['iron_status']}），"
        f"钙 {micronutrients['calcium_mg']}mg"
        f"（{micronutrients['calcium_status']}），"
        f"锌 {micronutrients['zinc_mg']}mg"
        f"（{micronutrients['zinc_status']}）"
    )
    print(
        f"  [性价比] 每元蛋白质 {today_protein_per_yuan}g，"
        f"每元热量 {today_kcal_per_yuan} kcal，"
        f"有金额餐数 {len(priced_meals)}"
    )

    streak = build_streak_status(
        user_id,
        daily_kcal_target,
        monthly_budget,
        today,
        daily_food_budget=daily_food_budget,
    )
    print(
        f"  [连续达标] 当前 {streak['current_streak_days']} 天，"
        f"历史最长 {streak['longest_streak_days']} 天，"
        f"装扮「{streak['outfit_name']}」"
    )

    return {
        "status": "ok",
        "user_id": user_id,
        "date": today_str,
        "today_spent_yuan": today_spent,
        "month_spent_yuan": month_spent,
        "today_kcal": today_kcal,
        "target_kcal": daily_kcal_target,
        "target_protein": protein_target_g,
        "target_carb": carb_target_g,
        "target_fat": fat_target_g,
        "eaten_kcal": today_kcal,
        "eaten_protein": eaten_protein,
        "eaten_carb": eaten_carb,
        "eaten_fat": eaten_fat,
        "remaining_kcal": daily_kcal_remaining,
        "remaining_protein": remaining_protein,
        "remaining_carb": remaining_carb,
        "remaining_fat": remaining_fat,
        "planned_spend": planned_spend,
        "planned_kcal": planned_kcal,
        "projected_today_spend_yuan": projected_today_spend,
        "projected_today_kcal": projected_today_kcal,
        "daily_kcal_target": daily_kcal_target,
        "goal_mode": normalize_goal_mode(budget["goal_mode"]),
        "goal_label": GOAL_MODES[normalize_goal_mode(budget["goal_mode"])],
        "protein_target_g": protein_target_g,
        "fat_target_g": fat_target_g,
        "carb_target_g": carb_target_g,
        "iron_target_mg": budget["iron_target_mg"],
        "calcium_target_mg": budget["calcium_target_mg"],
        "zinc_target_mg": budget["zinc_target_mg"],
        "eer_kcal": eer_kcal,
        "body_profile_set": body_profile_set,
        "micronutrients": micronutrients,
        "body_profile": {
            "gender": budget["gender"],
            "weight_kg": budget["weight_kg"],
            "height_cm": budget["height_cm"],
            "age": budget["age"],
            "activity_level": budget["activity_level"],
        },
        "daily_kcal_remaining": daily_kcal_remaining,
        "daily_kcal_remaining_after_plan": daily_kcal_remaining_after_plan,
        "daily_food_budget": effective_daily_budget,
        "daily_food_budget_set": daily_food_budget_set,
        "daily_food_budget_remaining": round(
            effective_daily_budget - today_spent, 2
        ),
        "daily_budget_source": daily_budget_source,
        "monthly_food_budget": monthly_budget,
        "monthly_budget_remaining": monthly_remaining,
        "monthly_budget_remaining_after_plan": monthly_remaining_after_plan,
        "remaining_days_in_month": remaining_days,
        "daily_allowance_remaining": daily_allowance,
        "daily_allowance_after_plan": daily_allowance_after_plan,
        "protein_status": protein_status,
        "sodium_status": sodium_status,
        "veg_status": veg_status,
        "protein_level_total": protein_total,
        "sodium_high_count": sodium_high_count,
        "veg_level_total": veg_total,
        "meal_count": len(rows),
        "planned_meal_count": len(plan_rows),
        "meals": meals,
        "planned_meals": planned_meals,
        "cost_effectiveness": cost_effectiveness,
        "streak": streak,
        "streak_days": streak["current_streak_days"],
        "longest_streak_days": streak["longest_streak_days"],
        "outfit_level": streak["outfit_level"],
        "outfit_name": streak["outfit_name"],
        "next_outfit_name": streak["next_outfit_name"],
        "days_to_next_outfit": streak["days_to_next_outfit"],
        "streak_note": streak["note"],
        "today_over_kcal": streak["today_over_kcal"],
        "today_over_budget": streak["today_over_budget"],
    }


def handle_micronutrient_status(user_id: str) -> dict:
    today_str = date.today().isoformat()

    try:
        with closing(connect_db()) as conn, conn:
            rows = conn.execute(
                """
                SELECT id, food_name, amount_yuan, meal_type, kcal_estimate,
                       protein_level, sodium_level, veg_level, logged_at
                FROM meal_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) = ?
                ORDER BY id
                """,
                (user_id, today_str),
            ).fetchall()
            ensure_budget_row(conn, user_id)
            budget = fetch_budget(conn, user_id)
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {
            "status": "error",
            "message": f"查询微量营养素失败: {exc}",
        }

    micronutrients = build_micronutrient_status(rows, budget)
    body_profile_set = all(
        budget[field] is not None
        for field in ("gender", "weight_kg", "height_cm", "age", "activity_level")
    )
    print(
        f"  [微量营养] 今日 {len(rows)} 餐："
        f"铁 {micronutrients['iron_mg']}mg/{micronutrients['iron_target_mg']}mg，"
        f"钙 {micronutrients['calcium_mg']}mg/"
        f"{micronutrients['calcium_target_mg']}mg，"
        f"锌 {micronutrients['zinc_mg']}mg/{micronutrients['zinc_target_mg']}mg"
    )

    return {
        "status": "ok",
        "date": today_str,
        "body_profile_set": body_profile_set,
        **micronutrients,
    }


def _value_grade(protein_per_yuan: float | None) -> str | None:
    if protein_per_yuan is None:
        return None
    if protein_per_yuan >= VALUE_PROTEIN_HIGH:
        return "高"
    if protein_per_yuan >= VALUE_PROTEIN_MID:
        return "中"
    return "低"


def resolve_daily_food_budget(
    budget: sqlite3.Row | dict,
    today: date,
) -> tuple[float, bool, str]:
    """返回（每日餐饮预算，是否用户明确设置，来源）。

    有每日预算就优先使用；旧数据没有时，沿用“月预算 / 当月天数”的兼容算法。
    """
    raw = budget["daily_food_budget"]
    if raw is not None and float(raw) > 0:
        return round(float(raw), 2), True, "daily"
    monthly = round(float(budget["monthly_food_budget"]), 2)
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    return round(monthly / days_in_month, 2), False, "monthly_average"


def build_streak_status(
    user_id: str,
    target_kcal: float,
    monthly_budget: float,
    today: date,
    daily_food_budget: float | None = None,
) -> dict:
    """按每日热量目标和每日餐饮预算，计算连续达标与装扮。

    优先使用用户明确设置的每日餐饮预算；没有设置时，才把月预算均摊到
    当月每一天。只统计有饮食记录的日期；没有记录的日期会打断“连续”，
    但历史最长仍然保留，已解锁的装扮不会因为某一天超标而收回。
    """
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    daily_budget_set = (
        daily_food_budget is not None and float(daily_food_budget) > 0
    )
    daily_budget = (
        round(float(daily_food_budget), 2)
        if daily_budget_set
        else round(float(monthly_budget) / days_in_month, 2)
    )
    daily_budget_source = "daily" if daily_budget_set else "monthly_average"
    estimate_note = (
        "按你设置的每日餐饮预算计算。"
        if daily_budget_set
        else "未设置每日预算，按当月月预算均摊到每天估算。"
    )
    start_date = today - timedelta(days=364)

    days: dict[str, dict] = {}
    try:
        with closing(connect_db()) as conn, conn:
            rows = conn.execute(
                """
                SELECT substr(logged_at, 1, 10) AS day,
                       SUM(kcal_estimate) AS kcal,
                       SUM(COALESCE(amount_yuan, 0)) AS spend
                FROM meal_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) >= ?
                GROUP BY day
                ORDER BY day
                """,
                (user_id, start_date.isoformat()),
            ).fetchall()
        days = {
            row["day"]: {
                "kcal": float(row["kcal"] or 0),
                "spend": round(float(row["spend"] or 0), 2),
            }
            for row in rows
        }
    except sqlite3.Error as exc:
        print(f"  [数据库错误] 连续达标查询失败: {exc}")
        return {
            "current_streak_days": 0,
            "streak_days": 0,
            "longest_streak_days": 0,
            "outfit_level": 0,
            "outfit_name": OUTFIT_LEVELS[0]["name"],
            "next_outfit_name": OUTFIT_LEVELS[1]["name"],
            "days_to_next_outfit": OUTFIT_LEVELS[1]["min_days"],
            "today_status": "未知",
            "today_over_kcal": 0,
            "today_over_budget": 0,
            "daily_budget_estimate": daily_budget,
            "daily_budget_source": daily_budget_source,
            "note": "暂时没能读取连续记录，今天先照常吃好。",
            "is_estimate": not daily_budget_set,
            "estimate_note": estimate_note,
        }

    def day_ok(info: dict) -> bool:
        return (
            info["kcal"] <= float(target_kcal) + 0.01
            and info["spend"] <= daily_budget + 0.01
        )

    today_key = today.isoformat()

    # 当前连续：今天有记录就从今天算；今天还没记录则从昨天往前算。
    cursor = today if today_key in days else today - timedelta(days=1)
    current_streak = 0
    while cursor.isoformat() in days and day_ok(days[cursor.isoformat()]):
        current_streak += 1
        cursor -= timedelta(days=1)

    # 历史最长连续：用于“解锁不收回”的正向激励。
    longest_streak = 0
    run = 0
    previous_day: date | None = None
    for day_key in sorted(days):
        current_day = date.fromisoformat(day_key)
        if day_ok(days[day_key]):
            if previous_day is not None and (current_day - previous_day).days == 1:
                run += 1
            else:
                run = 1
            longest_streak = max(longest_streak, run)
            previous_day = current_day
        else:
            run = 0
            previous_day = None

    outfit = OUTFIT_LEVELS[0]
    for candidate in OUTFIT_LEVELS:
        if longest_streak >= candidate["min_days"]:
            outfit = candidate

    next_outfit = next(
        (candidate for candidate in OUTFIT_LEVELS if candidate["level"] > outfit["level"]),
        None,
    )

    today_info = days.get(today_key)
    if today_info is None:
        today_status = "未记录"
        today_over_kcal = 0.0
        today_over_budget = 0.0
        if current_streak > 0:
            note = f"连续达标 {current_streak} 天，今天记录一下就接着算。"
            if outfit["level"] > 0:
                note += f"已解锁「{outfit['name']}」。"
        elif longest_streak > 0:
            note = (
                f"历史最长 {longest_streak} 天，已解锁「{outfit['name']}」；"
                "今天达标就重新开始。"
            )
        else:
            note = "今天达标就开启连续记录。"
    else:
        today_over_kcal = round(max(0.0, today_info["kcal"] - float(target_kcal)), 2)
        today_over_budget = round(max(0.0, today_info["spend"] - daily_budget), 2)
        if today_over_kcal > 0 or today_over_budget > 0:
            today_status = "超标"
            parts = []
            if today_over_kcal > 0:
                parts.append(f"热量多了 {today_over_kcal:g} kcal")
            if today_over_budget > 0:
                budget_label = "每日预算" if daily_budget_set else "日均预算"
                parts.append(f"比{budget_label}多花 {today_over_budget:g} 元")
            note = "今天" + "、".join(parts) + "，明天调整就好。"
        else:
            today_status = "达标"
            note = f"连续达标 {current_streak} 天，已解锁「{outfit['name']}」。"
            if next_outfit:
                note += f"再坚持 {max(0, next_outfit['min_days'] - longest_streak)} 天可解锁「{next_outfit['name']}」。"

    return {
        "current_streak_days": current_streak,
        "streak_days": current_streak,
        "longest_streak_days": longest_streak,
        "outfit_level": outfit["level"],
        "outfit_name": outfit["name"],
        "next_outfit_name": next_outfit["name"] if next_outfit else None,
        "days_to_next_outfit": (
            max(0, next_outfit["min_days"] - longest_streak)
            if next_outfit
            else None
        ),
        "today_status": today_status,
        "today_over_kcal": today_over_kcal,
        "today_over_budget": today_over_budget,
        "daily_budget_estimate": daily_budget,
        "daily_budget_source": daily_budget_source,
        "note": note,
        "is_estimate": not daily_budget_set,
        "estimate_note": estimate_note + "只统计有记录的日期。",
    }


def _swap_suggestion(food_name: str, nutrition: dict) -> str:
    if "奶茶" in food_name or "咖啡" in food_name:
        return "无糖茶、美式或纯牛奶"
    if any(word in food_name for word in ("炸鸡", "汉堡", "薯条", "披萨")):
        return "烤鸡/鸡胸 + 蔬菜，或食堂一荤两素"
    if "火锅" in food_name or "麻辣烫" in food_name:
        return "清汤锅、多菜少丸、少蘸料"
    if "烧烤" in food_name:
        return "烤蔬菜 + 瘦肉，少油少盐"
    if any(word in food_name for word in ("蛋糕", "甜品", "冰淇淋")):
        return "水果或无糖酸奶"
    if "黄焖鸡" in food_name:
        return "去皮鸡肉、少汤汁，再加一份青菜"
    if nutrition.get("fat_g", 0) >= 25:
        return "把油炸换成蒸煮/烤，再配一份蔬菜"
    return "食堂一荤两素，或加一份蔬菜和蛋白质"


def handle_check_opportunity_cost(
    arguments: dict, user_id: str, api_key: str | None = None
) -> dict:
    food_name = arguments.get("food_name")
    if not isinstance(food_name, str) or not food_name.strip():
        return {"status": "error", "error": "food_name 不能为空"}
    food_name = food_name.strip()

    portion_text = arguments.get("portion_text")
    if portion_text is not None:
        portion_text = str(portion_text).strip()[:60] or None

    amount_yuan = None
    raw_amount = arguments.get("amount_yuan")
    if raw_amount is not None and str(raw_amount).strip() != "":
        try:
            amount_yuan = float(raw_amount)
        except (TypeError, ValueError):
            return {"status": "error", "error": "amount_yuan 必须是数字"}
        if amount_yuan < 0:
            return {"status": "error", "error": "amount_yuan 不能为负数"}
        amount_yuan = round(amount_yuan, 2)

    nutrition, estimate_meta = resolve_food_nutrition(
        food_name, portion_text, api_key
    )
    if nutrition is None:
        return {
            "status": "needs_input",
            "needs_input": True,
            "food_name": food_name,
            "message": estimate_meta.get(
                "message", "无法可靠估算这份食物，请补充份量或手动录入。"
            ),
        }
    matched_food = nutrition.get("matched_food")
    kcal = float(nutrition["kcal"])
    protein_g = float(nutrition["protein_g"])
    fat_g = float(nutrition["fat_g"])
    veg_level = int(nutrition["veg"])
    sodium_level = int(nutrition["sodium"])

    summary = handle_today_summary(user_id)
    if summary.get("status") != "ok":
        return {
            "status": "error",
            "message": summary.get("message", "读取今日数据失败，无法估算机会成本"),
        }

    daily_allowance = summary.get("daily_allowance_remaining")
    kcal_remaining = summary.get("daily_kcal_remaining")
    excess_kcal = max(0.0, kcal - LIGHT_MEAL_BASELINE_KCAL)
    run_minutes = (
        int(math.ceil(excess_kcal / RUN_KCAL_PER_MIN))
        if excess_kcal > 0
        else 0
    )
    high_risk = (
        any(word in food_name for word in HIGH_RISK_FOOD_WORDS)
        or fat_g >= 25
        or (sodium_level >= 2 and veg_level == 0)
        or (kcal >= 600 and veg_level == 0)
    )
    will_exceed_kcal = (
        kcal_remaining is not None and kcal > float(kcal_remaining) + 0.01
    )
    will_exceed_budget = (
        amount_yuan is not None
        and daily_allowance is not None
        and amount_yuan > float(daily_allowance) + 0.01
    )
    snack_quota_yuan = (
        round(max(0.0, float(daily_allowance)) * SNACK_QUOTA_RATIO, 2)
        if daily_allowance is not None
        else None
    )
    snack_quota_days = (
        round(amount_yuan / snack_quota_yuan, 1)
        if amount_yuan is not None and snack_quota_yuan and snack_quota_yuan > 0
        else None
    )
    protein_per_yuan = (
        round_half_up(protein_g / amount_yuan, 2)
        if amount_yuan is not None and amount_yuan > 0
        else None
    )
    kcal_per_yuan = (
        round_half_up(kcal / amount_yuan, 2)
        if amount_yuan is not None and amount_yuan > 0
        else None
    )
    value_grade = _value_grade(protein_per_yuan)
    needs_attention = high_risk or will_exceed_kcal or will_exceed_budget
    suggestion = _swap_suggestion(food_name, nutrition)

    if needs_attention:
        parts = [f"这顿约 {kcal:g} kcal"]
        if excess_kcal > 0:
            parts.append(
                f"比一顿清淡正餐多约 {excess_kcal:g} kcal，"
                f"约需慢跑 {run_minutes} 分钟"
            )
        message = "，".join(parts) + "。"
        if amount_yuan is not None:
            if snack_quota_days is not None:
                message += (
                    f"{amount_yuan:g} 元约等于你 {snack_quota_days:g} 天的零食配额。"
                )
        if will_exceed_kcal:
            message += (
                f"吃完今日热量会超出 {round(kcal - float(kcal_remaining), 2):g} kcal。"
            )
        if will_exceed_budget:
            message += (
                f"今日可用余额会超 "
                f"{round(amount_yuan - float(daily_allowance), 2):g} 元。"
            )
        message += f"想满足口欲可以试试：{suggestion}。"
    else:
        message = f"这顿约 {kcal:g} kcal，蛋白质 {protein_g:g}g"
        if protein_per_yuan is not None:
            message += f"，每元蛋白质 {protein_per_yuan:g}g"
        message += "。按今天的余额看没有超标，搭配一份蔬菜会更稳。"

    result = {
        "status": "ok",
        "food_name": food_name,
        "matched_food": matched_food,
        "estimate_source": nutrition.get("estimate_source", "local"),
        "estimate_confidence": nutrition.get("estimate_confidence"),
        "estimate_low_kcal": nutrition.get("estimate_low_kcal"),
        "estimate_high_kcal": nutrition.get("estimate_high_kcal"),
        "is_ai_estimate": nutrition.get("estimate_source") == "ai",
        "amount_yuan": amount_yuan,
        "kcal": kcal,
        "protein_g": protein_g,
        "fat_g": fat_g,
        "veg_level": veg_level,
        "sodium_level": sodium_level,
        "protein_per_yuan": protein_per_yuan,
        "kcal_per_yuan": kcal_per_yuan,
        "value_grade": value_grade,
        "high_risk": high_risk,
        "needs_attention": needs_attention,
        "excess_kcal": excess_kcal,
        "run_minutes": run_minutes,
        "snack_quota_yuan": snack_quota_yuan,
        "snack_quota_days": snack_quota_days,
        "will_exceed_kcal": will_exceed_kcal,
        "will_exceed_budget": will_exceed_budget,
        "kcal_remaining": kcal_remaining,
        "daily_allowance_remaining": daily_allowance,
        "suggestion": suggestion,
        "message": message,
        "note": "热量消耗按 7.5 kcal/分钟估算；零食配额按每日可用余额的 30% 估算，仅作具象提醒。",
    }
    if nutrition.get("estimate_note"):
        result["estimate_note"] = nutrition["estimate_note"]
    print(
        f"  [机会成本] {food_name}：{kcal} kcal，"
        f"多约 {excess_kcal} kcal，慢跑 {run_minutes} 分钟；"
        f"高关注={high_risk}，超热量={will_exceed_kcal}，超预算={will_exceed_budget}"
    )
    return result


def handle_research_tip(arguments: dict) -> dict:
    topic = str(arguments.get("topic") or "general").strip().lower()
    entry = RESEARCH_TIPS.get(topic) or RESEARCH_TIPS["general"]
    print(f"  [小科普] topic={topic}，source={entry['source']}")
    return {
        "status": "ok",
        "topic": topic if topic in RESEARCH_TIPS else "general",
        "tip": entry["tip"],
        "source": entry["source"],
    }


def build_science_tip(user_id: str, offset: int = 0) -> dict:
    """返回一条每日科普：按成长等级解锁篇目，再按当天状态和日期挑选。"""
    user_id = (user_id or "default").strip() or "default"
    preferred_topic = None

    summary = handle_today_summary(user_id)
    outfit_level = 0
    if summary.get("status") == "ok":
        outfit_level = int(summary.get("outfit_level") or 0)
        if summary.get("sodium_status") == "偏高":
            preferred_topic = "sodium"
        elif summary.get("protein_status") == "偏少":
            preferred_topic = "protein"
        elif summary.get("veg_status") == "没吃到":
            preferred_topic = "veg"
        elif float(summary.get("eaten_kcal") or 0) > float(
            summary.get("target_kcal") or 0
        ) > 0:
            preferred_topic = "oil"

    # Lv.2：连续达标 3 天（outfit_level >= 1）；Lv.3：连续达标 14 天（>= 3）。
    level = 1 + (1 if outfit_level >= 1 else 0) + (1 if outfit_level >= 3 else 0)
    available = [
        article for article in SCIENCE_ARTICLES if article.get("level", 1) <= level
    ]
    total = len(available)
    base_index = date.today().toordinal() % total
    index = base_index
    if offset == 0 and preferred_topic:
        for candidate_index, article in enumerate(available):
            if article["topic"] == preferred_topic:
                index = candidate_index
                break
    else:
        index = (base_index + offset) % total

    article = available[index]
    next_note = (
        "已解锁全部科普。"
        if level >= 3
        else (
            "连续达标 3 天解锁更多科普。"
            if level == 1
            else "连续达标 14 天解锁全部科普。"
        )
    )
    print(
        f"  [每日科普] user={user_id}，level={level}，index={index}，"
        f"topic={article['topic']}，source={article['source']}"
    )
    return {
        "status": "ok",
        "user_id": user_id,
        "date": date.today().isoformat(),
        "level": level,
        "scene_level": level,
        "index": index,
        "total": total,
        "total_all": len(SCIENCE_ARTICLES),
        "next_level_note": next_note,
        "topic": article["topic"],
        "title": article["title"],
        "tag": article["tag"],
        "paragraphs": article["paragraphs"],
        "source": article["source"],
    }


def build_day_meal_summary(user_id: str, day: date) -> dict:
    """返回某一天的吃饭汇总：花费、热量、餐数。"""
    user_id = (user_id or "default").strip() or "default"
    day_str = day.isoformat()
    try:
        with closing(connect_db()) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS meal_count,
                       COALESCE(SUM(kcal_estimate), 0) AS kcal,
                       COALESCE(SUM(amount_yuan), 0) AS spent_yuan,
                       SUM(CASE WHEN amount_yuan IS NOT NULL THEN 1 ELSE 0 END)
                           AS priced_meal_count
                FROM meal_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) = ?
                """,
                (user_id, day_str),
            ).fetchone()
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"查询当日汇总失败: {exc}"}

    meal_count = int(row["meal_count"] or 0)
    return {
        "status": "ok",
        "date": day_str,
        "meal_count": meal_count,
        "kcal": int(row["kcal"] or 0),
        "spent_yuan": round(float(row["spent_yuan"] or 0), 2),
        "priced_meal_count": int(row["priced_meal_count"] or 0),
        "note": "只统计当天有记录的餐，没有记录时为空。",
    }


def handle_weekly_report(user_id: str) -> dict:
    end_date = date.today()
    start_date = end_date - timedelta(days=6)  # 含今天，共 7 个自然日
    start_str = start_date.isoformat()
    end_str = end_date.isoformat()

    try:
        with closing(connect_db()) as conn:
            meal_rows = conn.execute(
                """
                SELECT id, food_name, amount_yuan, kcal_estimate, logged_at
                FROM meal_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) BETWEEN ? AND ?
                ORDER BY logged_at, id
                """,
                (user_id, start_str, end_str),
            ).fetchall()
            diary_rows = conn.execute(
                """
                SELECT id, content, mood_tag, related_meal_id, logged_at
                FROM diary_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) BETWEEN ? AND ?
                ORDER BY logged_at, id
                """,
                (user_id, start_str, end_str),
            ).fetchall()
            plan_rows = conn.execute(
                """
                SELECT id, food_name, amount_yuan, meal_type,
                       kcal_estimate, planned_date, status
                FROM meal_plans
                WHERE user_id = ? AND planned_date BETWEEN ? AND ?
                ORDER BY planned_date, id
                """,
                (user_id, start_str, end_str),
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        return {"status": "error", "message": f"查询周报数据失败: {exc}"}

    total_spend = round(sum((row["amount_yuan"] or 0) for row in meal_rows), 2)
    total_kcal = sum(row["kcal_estimate"] for row in meal_rows)
    meal_count = len(meal_rows)

    plan_count = len(plan_rows)
    eaten_plan_count = sum(1 for row in plan_rows if row["status"] == "eaten")
    plan_execution_rate = (
        round(eaten_plan_count / plan_count * 100, 2) if plan_count else 0.0
    )

    mood_counter = Counter(
        row["mood_tag"] for row in diary_rows if row["mood_tag"]
    )
    if mood_counter:
        top_mood = sorted(
            mood_counter.items(), key=lambda item: (-item[1], item[0])
        )[0][0]
    else:
        top_mood = None
    mood_distribution = dict(mood_counter.most_common())

    daily_spend = defaultdict(float)
    daily_foods = defaultdict(list)
    for row in meal_rows:
        day = row["logged_at"][:10]
        daily_spend[day] += row["amount_yuan"] or 0
        daily_foods[day].append(row["food_name"])

    diary_moods_by_day = defaultdict(list)
    for row in diary_rows:
        day = row["logged_at"][:10]
        diary_moods_by_day[day].append(row["mood_tag"] or "平常")

    emotional_spending_days = []
    for day in sorted(diary_moods_by_day):
        spend = round(daily_spend.get(day, 0), 2)
        if spend > 25:
            emotional_spending_days.append(
                {
                    "date": day,
                    "spend_yuan": spend,
                    "moods": diary_moods_by_day[day],
                    "foods": daily_foods.get(day, []),
                }
            )
    emotional_spending_count = len(emotional_spending_days)

    canteen_count = 0
    takeout_count = 0
    other_count = 0
    for row in meal_rows:
        name = row["food_name"] or ""
        if "食堂" in name:
            canteen_count += 1
        elif any(keyword in name for keyword in ("外卖", "炸鸡", "奶茶")):
            takeout_count += 1
        else:
            other_count += 1

    def ratio(count: int) -> float:
        return round(count / meal_count * 100, 2) if meal_count else 0.0

    structure_analysis = {
        "canteen_count": canteen_count,
        "takeout_count": takeout_count,
        "other_count": other_count,
        "canteen_ratio": ratio(canteen_count),
        "takeout_ratio": ratio(takeout_count),
        "other_ratio": ratio(other_count),
        "total_meals": meal_count,
    }

    print(
        f"  [周报] {start_str} ~ {end_str}：{meal_count} 餐，"
        f"花费 {total_spend} 元，热量 {total_kcal} kcal"
    )
    print(
        f"  [周报] 计划执行 {eaten_plan_count}/{plan_count}"
        f"（{plan_execution_rate}%），top_mood={top_mood or '无记录'}，"
        f"情绪化消费 {emotional_spending_count} 天"
    )
    print(
        f"  [周报] 食堂 {canteen_count} 次 / 外卖 {takeout_count} 次 / "
        f"其他 {other_count} 次"
    )

    return {
        "status": "ok",
        "week_start": start_str,
        "week_end": end_str,
        "total_spend_yuan": total_spend,
        "total_kcal": total_kcal,
        "meal_count": meal_count,
        "plan_execution_rate": plan_execution_rate,
        "plan_count": plan_count,
        "eaten_plan_count": eaten_plan_count,
        "top_mood": top_mood,
        "mood_distribution": mood_distribution,
        "diary_count": len(diary_rows),
        "emotional_spending_count": emotional_spending_count,
        "emotional_spending_days": emotional_spending_days,
        "structure_analysis": structure_analysis,
    }


def build_trend_data(user_id: str, days: int = 7) -> dict:
    """按自然日汇总最近的饮食趋势，供周趋势图表和离线快照使用。"""
    try:
        range_days = int(days)
    except (TypeError, ValueError):
        range_days = 7
    range_days = max(1, min(30, range_days))

    end_date = date.today()
    start_date = end_date - timedelta(days=range_days - 1)
    start_str = start_date.isoformat()
    end_str = end_date.isoformat()

    try:
        with closing(connect_db()) as conn, conn:
            ensure_budget_row(conn, user_id)
            budget = fetch_budget(conn, user_id)
            rows = conn.execute(
                """
                SELECT substr(logged_at, 1, 10) AS day,
                       COALESCE(SUM(kcal_estimate), 0) AS kcal,
                       COALESCE(SUM(protein_g), 0) AS protein_g,
                       COALESCE(SUM(carb_g), 0) AS carb_g,
                       COALESCE(SUM(fat_g), 0) AS fat_g,
                       COALESCE(SUM(amount_yuan), 0) AS spend_yuan,
                       COUNT(*) AS meal_count
                FROM meal_logs
                WHERE user_id = ?
                  AND substr(logged_at, 1, 10) BETWEEN ? AND ?
                GROUP BY day
                ORDER BY day
                """,
                (user_id, start_str, end_str),
            ).fetchall()
    except sqlite3.Error as exc:
        print(f"  [数据库错误] 趋势查询失败: {exc}")
        return {"status": "error", "message": f"查询趋势数据失败: {exc}"}

    by_day = {
        row["day"]: {
            "kcal": int(row["kcal"] or 0),
            "protein_g": round(float(row["protein_g"] or 0), 1),
            "carb_g": round(float(row["carb_g"] or 0), 1),
            "fat_g": round(float(row["fat_g"] or 0), 1),
            "spend_yuan": round(float(row["spend_yuan"] or 0), 2),
            "meal_count": int(row["meal_count"] or 0),
        }
        for row in rows
    }

    daily_budget, daily_budget_set, daily_budget_source = resolve_daily_food_budget(
        budget, end_date
    )
    target_kcal = int(budget["daily_kcal_target"])
    target_protein = budget["protein_target_g"]
    target_carb = budget["carb_target_g"]
    target_fat = budget["fat_target_g"]
    weekday_names = "一二三四五六日"

    daily = []
    for offset in range(range_days):
        current = start_date + timedelta(days=offset)
        key = current.isoformat()
        info = by_day.get(
            key,
            {
                "kcal": 0,
                "protein_g": 0.0,
                "carb_g": 0.0,
                "fat_g": 0.0,
                "spend_yuan": 0.0,
                "meal_count": 0,
            },
        )
        if current == end_date:
            label = "今天"
        elif current == end_date - timedelta(days=1):
            label = "昨天"
        else:
            label = f"周{weekday_names[current.weekday()]}"
        daily.append(
            {
                "date": key,
                "weekday": f"周{weekday_names[current.weekday()]}",
                "label": label,
                **info,
                "over_kcal": round(max(0.0, info["kcal"] - target_kcal), 1),
                "over_budget": round(
                    max(0.0, info["spend_yuan"] - daily_budget), 2
                ),
            }
        )

    total_kcal = sum(item["kcal"] for item in daily)
    total_protein = round(sum(item["protein_g"] for item in daily), 1)
    total_carb = round(sum(item["carb_g"] for item in daily), 1)
    total_fat = round(sum(item["fat_g"] for item in daily), 1)
    total_spend = round(sum(item["spend_yuan"] for item in daily), 2)
    total_meals = sum(item["meal_count"] for item in daily)
    logged_days = sum(1 for item in daily if item["meal_count"] > 0)

    def average(total: float, divisor: int) -> float:
        return round(total / divisor, 2) if divisor else 0.0

    print(
        f"  [趋势] {start_str} ~ {end_str}：{range_days} 天，"
        f"{total_meals} 餐，热量 {total_kcal} kcal，花费 {total_spend} 元"
    )

    return {
        "status": "ok",
        "user_id": user_id,
        "range_days": range_days,
        "start_date": start_str,
        "end_date": end_str,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "daily": daily,
        "totals": {
            "kcal": total_kcal,
            "protein_g": total_protein,
            "carb_g": total_carb,
            "fat_g": total_fat,
            "spend_yuan": total_spend,
            "meal_count": total_meals,
            "logged_days": logged_days,
        },
        "averages": {
            "kcal_per_day": average(total_kcal, range_days),
            "kcal_per_logged_day": average(total_kcal, logged_days),
            "protein_g_per_day": average(total_protein, range_days),
            "carb_g_per_day": average(total_carb, range_days),
            "fat_g_per_day": average(total_fat, range_days),
            "spend_yuan_per_day": average(total_spend, range_days),
            "spend_yuan_per_logged_day": average(total_spend, logged_days),
        },
        "targets": {
            "kcal": target_kcal,
            "protein_g": target_protein,
            "carb_g": target_carb,
            "fat_g": target_fat,
            "daily_food_budget": daily_budget,
            "daily_food_budget_set": daily_budget_set,
            "daily_budget_source": daily_budget_source,
        },
        "source": "meal_logs",
    }


def handle_grounding_step(arguments: dict) -> dict:
    raw_step = arguments.get("step")
    if isinstance(raw_step, bool):
        return {"status": "error", "error": "step 必须是 1-5 的整数"}
    try:
        step_value = float(raw_step)
    except (TypeError, ValueError):
        return {"status": "error", "error": "step 必须是 1-5 的整数"}
    if not step_value.is_integer():
        return {"status": "error", "error": "step 必须是 1-5 的整数"}

    step = int(step_value)
    if step not in GROUNDING_STEPS:
        return {"status": "error", "error": "step 必须是 1-5 的整数"}

    instruction = GROUNDING_STEPS[step]
    next_step = step - 1 if step > 1 else None
    print(f"  [接地法] step={step}，下一步={next_step}")

    return {
        "status": "ok",
        "step": step,
        "instruction": instruction,
        "next_step": next_step,
        "total_steps": 5,
    }


def handle_coping_strategy(arguments: dict) -> dict:
    intensity_raw = arguments.get("intensity")
    if not isinstance(intensity_raw, str):
        return {
            "status": "error",
            "error": "intensity 必须是 mild/moderate/high",
        }
    intensity = intensity_raw.strip().lower()
    if intensity not in {"mild", "moderate", "high"}:
        return {
            "status": "error",
            "error": "intensity 必须是 mild/moderate/high",
        }

    raw_step = arguments.get("step")
    step = None
    if raw_step is not None:
        if isinstance(raw_step, bool):
            return {"status": "error", "error": "step 必须是 1-5 的整数"}
        try:
            step_value = float(raw_step)
        except (TypeError, ValueError):
            return {"status": "error", "error": "step 必须是 1-5 的整数"}
        if not step_value.is_integer():
            return {"status": "error", "error": "step 必须是 1-5 的整数"}
        step = int(step_value)
        if step not in FIVE_D_STEPS:
            return {"status": "error", "error": "step 必须是 1-5 的整数"}

    if intensity == "mild":
        print("  [应对策略] mild：5 分钟延迟 + 感官重置/呼吸")
        return {
            "status": "ok",
            "intensity": intensity,
            "strategy": "delay_and_sensory_reset",
            "guidance": (
                "先等 5 分钟再决定。可以选一个感官重置：用冷水洗把脸，"
                "或握住一块冰感受温度；也可以做 3 分钟呼吸冥想，"
                "只关注吸气和呼气。"
            ),
            "options": [
                "5 分钟延迟 + 冷水洗脸/握冰",
                "5 分钟延迟 + 3 分钟呼吸冥想",
            ],
            "next_step": None,
            "note": "一次只提供一种选择，不要长篇说教。",
        }

    if intensity == "high" and step is None:
        print("  [应对策略] high：先稳定情绪，再进入 5 Ds")
        return {
            "status": "ok",
            "intensity": intensity,
            "strategy": "stabilize_then_5ds",
            "guidance": (
                "先共情，告诉用户“这么难受还想控制自己，已经很不容易了”。"
                "先不讨论吃不吃，也不记录热量。"
                "使用 get_grounding_step 从 step=5 开始做 5-4-3-2-1 接地，"
                "一次一步。等用户情绪稍稳后，再进入 5 Ds。"
            ),
            "empathy_hint": (
                "先接住情绪，肯定用户愿意说出来；不要急着分析或给建议。"
            ),
            "grounding_required": True,
            "grounding_start_step": 5,
            "after_grounding": (
                "调用 get_coping_strategy(intensity='moderate', step=1) "
                "进入 5 Ds"
            ),
            "next_step": None,
        }

    current_step = step if step is not None else 1
    entry = FIVE_D_STEPS[current_step]
    next_step = current_step + 1 if current_step < 5 else None
    print(
        f"  [应对策略] {intensity}：5 Ds 第 {current_step} 步 "
        f"({entry['title']})"
    )

    return {
        "status": "ok",
        "intensity": intensity,
        "strategy": "5_ds",
        "step": current_step,
        "total_steps": 5,
        "title": entry["title"],
        "instruction": entry["instruction"],
        "next_step": next_step,
        "note": "一次只引导一步，用户回应后再调用下一步。",
    }


def execute_tool(
    name: str,
    raw_arguments: str,
    user_id: str,
    api_key: str | None = None,
) -> str:
    """解析参数、分发到对应工具，并返回 JSON 字符串。

    ``api_key`` 只在本次工具调用内用于未收录食物的 AI 估算，
    不写日志、不落库、不缓存。
    """
    print(f"[工具执行] {name}")

    try:
        arguments = json.loads(raw_arguments) if raw_arguments else {}
        if not isinstance(arguments, dict):
            raise ValueError("参数必须是 JSON 对象")
    except (json.JSONDecodeError, ValueError) as exc:
        result = {"status": "error", "error": f"参数解析失败: {exc}"}
        output = json.dumps(result, ensure_ascii=False)
        print(f"  参数解析失败: {raw_arguments!r}")
        print(f"  返回: {output}")
        return output

    if arguments:
        for key, value in arguments.items():
            print(f"  {key} = {value!r}")
    else:
        print("  (无参数)")

    if name == "record_meal":
        result = handle_record_meal(arguments, user_id, api_key)
    elif name == "record_expense":
        result = handle_record_expense(arguments)
    elif name == "set_budget":
        result = handle_set_budget(arguments, user_id)
    elif name == "set_body_profile":
        result = handle_set_body_profile(arguments, user_id)
    elif name == "get_grounding_step":
        result = handle_grounding_step(arguments)
    elif name == "get_coping_strategy":
        result = handle_coping_strategy(arguments)
    elif name == "get_micronutrient_status":
        result = handle_micronutrient_status(user_id)
    elif name == "check_opportunity_cost":
        result = handle_check_opportunity_cost(arguments, user_id, api_key)
    elif name == "get_research_tip":
        result = handle_research_tip(arguments)
    elif name == "plan_meal":
        result = handle_plan_meal(arguments, user_id, api_key)
    elif name == "log_diary":
        result = handle_log_diary(arguments, user_id)
    elif name == "get_today_summary":
        result = handle_today_summary(user_id)
    elif name == "get_weekly_report":
        result = handle_weekly_report(user_id)
    else:
        result = {"status": "error", "error": f"未知工具: {name}"}

    output = json.dumps(result, ensure_ascii=False)
    print(f"  返回: {output}")
    return output


# ---------------------------------------------------------------------------
# 本地语音转写（Vosk，离线）
# ---------------------------------------------------------------------------

_vosk_model = None
_vosk_lock = threading.Lock()
_VOSK_GRAMMAR_PHRASES = [
    "中午 吃 了 食堂 一 荤 两 素 十八 元",
    "中午 吃 了 食堂 一 荤 两 素 十五 元",
    "晚上 吃 了 食堂 一 荤 两 素 十五 元",
    "中午 吃 了 黄焖鸡 十八 元",
    "晚上 吃 了 黄焖鸡 二十 元",
    "我 中午 吃 了 黄焖鸡 十八 元",
    "我 晚上 吃 了 炸鸡 三十 元",
    "中午 吃 了 牛肉面 十五 元",
    "早餐 吃 了 鸡蛋 灌饼 八 元",
    "加餐 吃 了 无糖 酸奶 八 元",
    "今天 跑 了 三十分钟",
    "今天 走 了 八千 步",
    "[unk]",
]


def get_vosk_model():
    """懒加载 Vosk 中文小模型；第一次约 1–2 秒。"""
    global _vosk_model
    if _vosk_model is not None:
        return _vosk_model
    with _vosk_lock:
        if _vosk_model is not None:
            return _vosk_model
        try:
            from vosk import Model, SetLogLevel
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("本地语音组件未安装（vosk）") from exc
        if not VOSK_MODEL_DIR.exists():
            zip_path = BUNDLE_DIR / "models" / "vosk-model-small-cn-0.22.zip"
            if not zip_path.exists():
                # 源码首次运行时按需下载（桌面安装包已内置，不会走这里）。
                print("  [语音] 首次使用，正在下载本地语音模型…")
                try:
                    zip_path.parent.mkdir(parents=True, exist_ok=True)
                    with urllib.request.urlopen(VOSK_MODEL_URL, timeout=180) as resp, open(zip_path, "wb") as out:
                        shutil.copyfileobj(resp, out)
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(
                        "本地语音模型未找到，下载也失败了；请手动运行 scripts/download_vosk_model.py"
                    ) from exc
            if zip_path.exists():
                import zipfile

                with zipfile.ZipFile(zip_path) as zf:
                    zf.extractall(zip_path.parent)
            if not VOSK_MODEL_DIR.exists():
                raise RuntimeError(
                    "本地语音模型未找到，请运行 scripts/download_vosk_model.py"
                )
        SetLogLevel(-1)
        _vosk_model = Model(str(VOSK_MODEL_DIR))
        return _vosk_model


def _resample_pcm16(pcm: bytes, source_rate: int, target_rate: int = 16000) -> bytes:
    import numpy as np

    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    if source_rate == target_rate:
        return samples.astype(np.int16).tobytes()
    target_len = max(1, int(round(len(samples) * target_rate / source_rate)))
    indices = np.linspace(0, len(samples) - 1, target_len)
    resampled = np.interp(indices, np.arange(len(samples)), samples)
    return resampled.astype(np.int16).tobytes()


def transcribe_wav_bytes(audio_bytes: bytes) -> dict:
    """把 16k/其他采样率的单声道 16-bit WAV 转成中文文本。"""
    if len(audio_bytes) > 8 * 1024 * 1024:
        raise ValueError("录音太长，请控制在 15 秒以内")
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
    except wave.Error as exc:
        raise ValueError("录音格式需为 WAV") from exc
    if width != 2:
        raise ValueError("录音需为 16-bit PCM WAV")
    if not frames:
        raise ValueError("录音为空")

    import numpy as np

    samples = np.frombuffer(frames, dtype=np.int16)
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.int16)
    pcm = _resample_pcm16(samples.tobytes(), rate, 16000)
    duration = len(pcm) / 2 / 16000
    if duration < 0.25:
        raise ValueError("录音太短，请说完后再点结束")
    if duration > 20:
        raise ValueError("录音超过 20 秒，请控制在 15 秒内")

    from vosk import KaldiRecognizer

    model = get_vosk_model()
    grammar = json.dumps(_VOSK_GRAMMAR_PHRASES, ensure_ascii=False)
    rec = KaldiRecognizer(model, 16000, grammar)
    rec.AcceptWaveform(pcm)
    result = json.loads(rec.FinalResult())
    text = str(result.get("text") or "").strip()
    if not text or "[unk]" in text:
        # 领域短语没覆盖到的时候，退回自由识别，至少给用户一个可改的文本。
        free_rec = KaldiRecognizer(model, 16000)
        free_rec.AcceptWaveform(pcm)
        free_result = json.loads(free_rec.FinalResult())
        free_text = str(free_result.get("text") or "").strip()
        if free_text and (not text or "[unk]" in text):
            text = free_text
    return {"text": text.replace(" ", ""), "raw_text": text, "duration_sec": round(duration, 2)}


# ---------------------------------------------------------------------------
# Agent 核心
# ---------------------------------------------------------------------------

_client: OpenAI | None = None
_client_lock = threading.Lock()

# 每个 user_id 保留一份对话历史，服务运行期间有效。
_conversations: dict[str, list[dict]] = {}
_agent_lock = threading.Lock()


def get_client(api_key: str | None = None) -> OpenAI:
    """返回 OpenAI 客户端。

    网页请求携带用户自己的 DeepSeek Key 时，按请求临时创建客户端；
    密钥不缓存、不落库、不打印。环境变量只保留给 test_agent.py 等
    本地脚本和开发者自测使用，网页端不会回退到服务端 Key。
    """
    global _client

    if api_key and api_key.strip():
        return OpenAI(api_key=api_key.strip(), base_url=BASE_URL)

    if _client is None:
        with _client_lock:
            if _client is None:
                env_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
                if not env_key:
                    raise RuntimeError(
                        "未设置环境变量 DEEPSEEK_API_KEY；网页聊天请让用户"
                        "在右上角钥匙按钮填写自己的 Key。"
                    )
                _client = OpenAI(api_key=env_key, base_url=BASE_URL)

    return _client


def deepseek_error_to_http(exc: Exception) -> HTTPException:
    """把 DeepSeek/OpenAI 常见错误翻译成用户能看懂的中文。"""
    status_code = getattr(exc, "status_code", None)
    text = str(exc).lower()
    if status_code == 401 or "authentication" in type(exc).__name__.lower():
        return HTTPException(
            status_code=401,
            detail="DeepSeek API Key 无效或已过期，请重新填写。",
        )
    if (
        status_code == 402
        or "insufficient balance" in text
        or "insufficient_quota" in text
        or "余额" in text
        or "额度" in text
        or "quota" in text
    ):
        return HTTPException(
            status_code=402,
            detail="DeepSeek 账户额度已耗尽，请充值或更换 API Key。",
        )
    if status_code == 429 or "rate limit" in text:
        return HTTPException(
            status_code=429,
            detail="调用太频繁或额度受限，请稍后再试。",
        )
    return HTTPException(
        status_code=502,
        detail="Agent 调用失败，请检查 API Key、网络和后端日志。",
    )


def _compact_history(history: list[dict], scene: str | None = None) -> list[dict]:
    """返回 system prompt + 最近 MAX_HISTORY_MESSAGES 条问答消息。

    工具调用过程会产生 assistant(tool_calls) 和 role=tool 消息。
    这些中间消息不进入长期历史，避免滑动窗口截断后出现孤立的 tool 消息，
    导致 DeepSeek 因消息配对不完整而报错。最终回复会作为普通 assistant
    消息保留下来，足够维持多轮对话上下文。
    """
    dialogue = [
        message
        for message in history
        if message.get("role") in ("user", "assistant")
        and not message.get("tool_calls")
    ]
    system_content = SYSTEM_PROMPT
    if scene in SCENE_GUIDANCE:
        system_content += (
            f"\n【本轮场景】{SCENE_LABELS.get(scene, scene)}（{scene}）。"
            f"适配建议方向：{SCENE_GUIDANCE[scene]}"
        )
    return [
        {"role": "system", "content": system_content},
        *dialogue[-MAX_HISTORY_MESSAGES:],
    ]


# 完成态的进食动词：用来兜住“模型不调工具却宣称已记录”的情况。
_FOOD_RECORD_PATTERN = re.compile(
    r"(刚吃|刚喝|吃了|喝了|吃了个|喝了个|吃完了|喝完了|吃过|喝过|"
    r"吃掉了|喝掉了|炫了|炫了个|干掉了|点了一份|点了个|来了一份|来了一碗|来了一杯)"
)

FOOD_RECORD_NUDGE = (
    "（内部提醒：上一句很可能是在描述今天已经吃/喝掉的东西和花费。"
    "请先用 record_meal 把这条饮食记录写入数据库（食物、金额、餐次、热量与三大营养素），"
    "需要时再调用 get_today_summary；严禁在未调用工具的情况下声称“已记好”，"
    "也不要自己心算热量或余额。如果这句话说的并不是今天吃的东西，请忽略本提醒并直接回答。）"
)


def _looks_like_food_record(text: str) -> bool:
    """粗判一句话是否在描述“已经发生的饮食 + 花费”。

    仅当同时出现完成态进食动词和阿拉伯数字时成立，用于兜住模型偶尔
    不调用 record_meal 就直接宣称已记录的情况；正常请求路径不受影响。
    """
    if not text:
        return False
    return bool(_FOOD_RECORD_PATTERN.search(text)) and bool(re.search(r"\d", text))


def _run_agent_loop(
    client: OpenAI,
    messages: list,
    user_id: str,
    api_key: str | None = None,
    require_record_progress: bool = False,
) -> str:
    nudged = False
    tools_called = False
    for round_no in range(1, MAX_TOOL_ROUNDS + 1):
        response = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            temperature=0.0,
        )
        message = response.choices[0].message

        assistant_message = {
            "role": "assistant",
            "content": message.content or "",
        }

        if not message.tool_calls:
            # 明确在描述“刚吃了/刚喝了 + 金额”却完全没调用任何工具时，提醒一次再重试。
            # 已经调用过工具则说明数据已落库，不再重复打断。
            # 提前的回复不写进历史，避免把未落库的“已记好”带进后续对话。
            if require_record_progress and not nudged and not tools_called:
                nudged = True
                print("[守卫] 检测到饮食记录意图但未调用工具，追加提醒后重试一次")
                messages.append({"role": "user", "content": FOOD_RECORD_NUDGE})
                continue
            messages.append(assistant_message)
            reply = message.content or "(空回复)"
            print(f"[模型最终回复] {reply}")
            return reply

        tools_called = True
        print(f"[模型] 第 {round_no} 轮：请求调用 {len(message.tool_calls)} 个工具")

        if message.content:
            print(f"[模型附言] {message.content}")

        tool_calls_payload = []
        for index, tool_call in enumerate(message.tool_calls, start=1):
            function_name = tool_call.function.name
            raw_arguments = tool_call.function.arguments or "{}"

            try:
                pretty_arguments = json.dumps(
                    json.loads(raw_arguments), ensure_ascii=False
                )
            except json.JSONDecodeError:
                pretty_arguments = raw_arguments

            print(f"  -> 调用 {index}: {function_name}")
            print(f"     参数: {pretty_arguments}")

            tool_calls_payload.append(
                {
                    "id": tool_call.id,
                    "type": "function",
                    "function": {
                        "name": function_name,
                        "arguments": raw_arguments,
                    },
                }
            )

        # DeepSeek 要求带 tool_calls 的 assistant 消息必须排在其 tool 结果之前。
        assistant_message["tool_calls"] = tool_calls_payload
        messages.append(assistant_message)

        for tool_call in message.tool_calls:
            tool_result = execute_tool(
                tool_call.function.name,
                tool_call.function.arguments or "{}",
                user_id,
                api_key,
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": tool_result,
                }
            )

    raise RuntimeError("模型连续调用工具次数过多，未生成最终回复。")


def chat_with_agent(
    user_message: str,
    user_id: str = "default",
    api_key: str | None = None,
    scene: str | None = None,
) -> str:
    """处理一条用户消息，返回 Agent 的最终文本回复。"""
    user_message = user_message.strip()
    if not user_message:
        raise ValueError("消息不能为空")

    user_id = (user_id or "default").strip() or "default"
    resolved_scene = scene if scene in SCENE_GUIDANCE else detect_scene(user_message)
    client = get_client(api_key)

    # 串行处理，避免同一份对话历史被并发修改。
    with _agent_lock:
        history = _conversations.setdefault(user_id, [])
        # 先在副本上工作，成功后再写回，避免异常请求污染历史。
        # 每轮都重建 system prompt，保证提示词修改后无需重启会话即可生效。
        messages = _compact_history(history, resolved_scene)
        messages.append({"role": "user", "content": user_message})

        print(
            f"\n[会话:{user_id}] 用户：{user_message}"
            f"（场景 {resolved_scene or '保持'}，历史 {len(messages) - 1} 条，不含 system）"
        )
        reply = _run_agent_loop(
            client,
            messages,
            user_id,
            api_key,
            require_record_progress=_looks_like_food_record(user_message),
        )

        # 内部提醒只用于本轮纠偏，不写回长期对话历史。
        internal_messages = {FOOD_RECORD_NUDGE}
        messages[:] = [
            message
            for message in messages
            if message.get("content") not in internal_messages
        ]

        history[:] = _compact_history(messages, resolved_scene)
        return reply


# ---------------------------------------------------------------------------
# FastAPI 应用
# ---------------------------------------------------------------------------


def _detect_lan_ip() -> str | None:
    """尽力探测本机局域网 IPv4；失败时返回 None（不影响服务启动）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # UDP connect 不会真的发包，只用来让系统选择出口网卡。
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        print(
            "[提示] 未检测到服务端 DEEPSEEK_API_KEY；网页聊天会要求用户"
            "在右上角钥匙按钮填写自己的 Key（test_agent.py 仍可用环境变量）。"
        )
    print("[服务] 聊天页面：http://127.0.0.1:8000")
    lan_ip = _detect_lan_ip()
    if lan_ip and not lan_ip.startswith("127."):
        print(
            f"[服务] 局域网访问（需用 --host 0.0.0.0 启动）："
            f"http://{lan_ip}:8000"
        )
    print(
        "[提示] 查本机局域网 IP：Windows 运行 ipconfig，"
        "找到“IPv4 地址”（如 192.168.1.23）。"
    )
    print(
        "[提示] 手机与电脑需连同一个 Wi-Fi；"
        "Windows 防火墙需允许 Python 访问专用网络。"
    )
    yield


app = FastAPI(title="减脂搭子", lifespan=lifespan)

# 页面与接口同源，无需 CORS。


class ChatRequest(BaseModel):
    message: str
    user_id: str = "default"
    # SecretStr 会在对象 repr/日志中隐藏密钥；请求结束后不持久化。
    api_key: SecretStr | None = None


class TranscribeRequest(BaseModel):
    user_id: str = "default"
    audio: str


class ChatResponse(BaseModel):
    reply: str
    scene: str | None = None


class SceneRequest(BaseModel):
    user_id: str = "default"
    scene: str | None = None
    message: str = ""


class FoodEstimateRequest(BaseModel):
    user_id: str = "default"
    food_name: str
    portion_text: str | None = None
    quantity_g: float | None = None
    api_key: SecretStr


class ManualMealRequest(BaseModel):
    user_id: str = "default"
    food_name: str
    quantity_g: float
    meal_type: str | None = None
    amount_yuan: float | None = None
    per_100g: dict | None = None
    source: str | None = None
    photo_id: int | None = None
    estimate_confidence: str | None = None
    estimate_low_kcal: int | None = None
    estimate_high_kcal: int | None = None
    estimate_note: str | None = None
    portion_text: str | None = None


class DormProfileRequest(BaseModel):
    user_id: str = "default"
    appliances: list[str] = []
    region: str | None = None
    note: str | None = None


class DormSuggestRequest(BaseModel):
    user_id: str = "default"
    api_key: SecretStr
    cuisine: str = "chinese"


class CommunityCreateRequest(BaseModel):
    user_id: str = "default"
    name: str
    school: str
    description: str | None = None


class CommunityPostRequest(BaseModel):
    user_id: str = "default"
    post_type: str = "post"
    content: str = ""
    item: str | None = None
    price: float | None = None
    deadline: str | None = None
    photo_id: int | None = None


class CommunityCommentRequest(BaseModel):
    user_id: str = "default"
    content: str


class CommunityMemberRequest(BaseModel):
    user_id: str = "default"


class DormCustomRecipeRequest(BaseModel):
    user_id: str = "default"
    name: str
    cuisine: str = "chinese"
    cost_yuan: float | None = None
    kcal: int | None = None
    protein_g: float | None = None
    carb_g: float | None = None
    fat_g: float | None = None
    tools: list[str] = []
    steps: list[str] = []
    storage_fridge: str | None = None
    storage_no_fridge: str | None = None
    source: str | None = None


class ExerciseRequest(BaseModel):
    user_id: str = "default"
    exercise: str
    duration_min: int | None = None
    sets: int | None = None
    reps: int | None = None
    load_kg: float | None = None
    feeling: str | None = None
    photo_id: int | None = None


class MealUpdateRequest(BaseModel):
    user_id: str = "default"
    food_name: str
    amount_yuan: float | None = None
    meal_type: str | None = None
    kcal_estimate: int
    protein_g: float = 0
    carb_g: float = 0
    fat_g: float = 0
    quantity_g: float | None = None


class DiaryUpdateRequest(BaseModel):
    user_id: str = "default"
    content: str
    mood_tag: str | None = None


class PlanUpdateRequest(BaseModel):
    user_id: str = "default"
    food_name: str
    amount_yuan: float | None = None
    meal_type: str | None = None
    kcal_estimate: int
    planned_date: str
    status: str = "pending"


class WeightRequest(BaseModel):
    user_id: str = "default"
    weight_kg: float
    log_date: str | None = None


class WeightUpdateRequest(BaseModel):
    user_id: str = "default"
    weight_kg: float
    log_date: str


class DiaryRequest(BaseModel):
    user_id: str = "default"
    content: str
    mood_tag: str = "平常"
    related_food: str | None = None
    photo_id: int | None = None


class PhotoRequest(BaseModel):
    user_id: str = "default"
    data: str
    filename: str | None = None


class GoalModeRequest(BaseModel):
    user_id: str = "default"
    goal_mode: str


class SceneScheduleRequest(BaseModel):
    user_id: str = "default"
    scene: str
    start_min: int
    end_min: int
    enabled: bool = True


class SceneResponse(BaseModel):
    status: str = "ok"
    user_id: str
    scene: str
    action: str
    label: str
    source: str
    message: str | None = None


class BudgetRequest(BaseModel):
    user_id: str = "default"
    daily_food_budget: float | None = None
    monthly_food_budget: float | None = None
    daily_kcal_target: float | None = None


class StatusResponse(BaseModel):
    date: str
    today_spent_yuan: float
    planned_spend_yuan: float
    remaining_food_budget_yuan: float
    remaining_kcal: float
    planned_meal_count: int

    # 主仪表盘使用的预算与营养目标字段。
    monthly_food_budget: float
    month_spent_yuan: float
    monthly_budget_remaining: float
    daily_food_budget: float
    daily_food_budget_set: bool
    daily_food_budget_remaining: float
    daily_budget_source: str
    target_kcal: float
    daily_kcal_target: float | None = None
    daily_kcal_customized: bool = False
    goal_mode: str = "fat_loss"
    goal_label: str = "减脂"
    weight_kg: float | None = None
    target_protein: float | None = None
    target_carb: float | None = None
    target_fat: float | None = None
    iron_target_mg: float | None = None
    calcium_target_mg: float | None = None
    zinc_target_mg: float | None = None
    eaten_kcal: float
    eaten_protein: float
    eaten_carb: float
    eaten_fat: float
    body_profile_set: bool

    # 连续达标与 3D 装扮。
    streak_days: int = 0
    longest_streak_days: int = 0
    outfit_level: int = 0
    outfit_name: str = "基础豆绿"
    next_outfit_name: str | None = None
    days_to_next_outfit: int | None = None
    streak_note: str = ""
    scene_level: int = 1
    scene_level_next_days: int | None = None
    meal_count: int = 0
    yesterday: dict | None = None
    today_over_kcal: float = 0
    today_over_budget: float = 0


class ProfileCheckResponse(BaseModel):
    has_profile: bool


class OnboardingRequest(BaseModel):
    user_id: str = "default"
    gender: str
    age: int
    height_cm: float
    weight_kg: float
    activity_level: str = "sedentary"
    monthly_food_budget: float = 600.0
    daily_food_budget: float | None = None
    goal_mode: str = "fat_loss"
    dorm_appliances: list[str] = []
    region: str = "全国"


@app.get("/api/health")
def health() -> dict:
    """Render/Railway 健康检查，不读用户数据。"""
    return {"status": "ok", "service": "doulv-app"}


@app.get("/api/status", response_model=StatusResponse)
def status(user_id: str = "default") -> StatusResponse:
    """轻量状态接口：不调用大模型，直接复用数据库汇总逻辑。"""
    user_id = (user_id or "default").strip() or "default"
    summary = handle_today_summary(user_id)
    if summary.get("status") != "ok":
        raise HTTPException(
            status_code=500,
            detail=summary.get("message", "查询今日状态失败"),
        )

    profile = summary.get("body_profile") or {}
    gender = (profile.get("gender") or "female").strip().lower()
    eer_kcal = float(summary.get("eer_kcal") or 0)
    standard_target = (
        max(MIN_CUT_KCAL.get(gender, MIN_CUT_KCAL["female"]), eer_kcal - CUT_KCAL_DEFICIT)
        if eer_kcal
        else None
    )
    kcal_customized = bool(
        standard_target is not None
        and abs(float(summary["target_kcal"]) - standard_target) > 0.5
    )

    outfit_level = int(summary.get("outfit_level") or 0)
    scene_level = 1 + (1 if outfit_level >= 1 else 0) + (1 if outfit_level >= 3 else 0)
    scene_level_next_days = 3 if scene_level == 1 else (14 if scene_level == 2 else None)

    yesterday_summary = build_day_meal_summary(
        user_id, date.today() - timedelta(days=1)
    )
    if yesterday_summary.get("status") != "ok":
        yesterday_summary = None

    return StatusResponse(
        date=summary["date"],
        today_spent_yuan=summary["today_spent_yuan"],
        planned_spend_yuan=summary["planned_spend"],
        remaining_food_budget_yuan=summary["daily_allowance_remaining"],
        remaining_kcal=summary["daily_kcal_remaining"],
        planned_meal_count=summary["planned_meal_count"],
        monthly_food_budget=summary["monthly_food_budget"],
        month_spent_yuan=summary["month_spent_yuan"],
        monthly_budget_remaining=summary["monthly_budget_remaining"],
        daily_food_budget=summary["daily_food_budget"],
        daily_food_budget_set=summary["daily_food_budget_set"],
        daily_food_budget_remaining=summary["daily_food_budget_remaining"],
        daily_budget_source=summary["daily_budget_source"],
        target_kcal=summary["target_kcal"],
        daily_kcal_target=summary["target_kcal"],
        daily_kcal_customized=kcal_customized,
        goal_mode=summary.get("goal_mode", "fat_loss"),
        goal_label=summary.get("goal_label", "减脂"),
        weight_kg=(summary.get("body_profile") or {}).get("weight_kg"),
        target_protein=summary["target_protein"],
        target_carb=summary["target_carb"],
        target_fat=summary["target_fat"],
        iron_target_mg=summary["iron_target_mg"],
        calcium_target_mg=summary["calcium_target_mg"],
        zinc_target_mg=summary["zinc_target_mg"],
        eaten_kcal=summary["eaten_kcal"],
        eaten_protein=summary["eaten_protein"],
        eaten_carb=summary["eaten_carb"],
        eaten_fat=summary["eaten_fat"],
        body_profile_set=summary["body_profile_set"],
        streak_days=summary["streak_days"],
        longest_streak_days=summary["longest_streak_days"],
        outfit_level=summary["outfit_level"],
        outfit_name=summary["outfit_name"],
        next_outfit_name=summary["next_outfit_name"],
        days_to_next_outfit=summary["days_to_next_outfit"],
        streak_note=summary["streak_note"],
        scene_level=scene_level,
        scene_level_next_days=scene_level_next_days,
        meal_count=int(summary.get("meal_count") or 0),
        yesterday=yesterday_summary,
        today_over_kcal=summary["today_over_kcal"],
        today_over_budget=summary["today_over_budget"],
    )


@app.get("/api/check_profile", response_model=ProfileCheckResponse)
def check_profile(user_id: str = "default") -> ProfileCheckResponse:
    """检查该用户是否已经完成身体档案设置。"""
    user_id = (user_id or "default").strip() or "default"
    profile_fields = ("gender", "weight_kg", "height_cm", "age", "activity_level")

    try:
        with closing(connect_db()) as conn:
            row = conn.execute(
                f"SELECT {', '.join(profile_fields)} "
                "FROM budgets WHERE user_id = ?",
                (user_id,),
            ).fetchone()
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        raise HTTPException(
            status_code=500,
            detail=f"检查身体档案失败: {exc}",
        ) from exc

    has_profile = bool(row) and all(row[field] is not None for field in profile_fields)
    return ProfileCheckResponse(has_profile=has_profile)


@app.post("/api/onboarding")
def onboarding(request: OnboardingRequest) -> dict:
    """新手引导：保存身体档案、计算营养目标并初始化每日餐饮预算。"""
    user_id = (request.user_id or "default").strip() or "default"
    today = date.today()
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    daily_budget = None
    if request.daily_food_budget is not None:
        daily_budget = float(request.daily_food_budget)
        if not math.isfinite(daily_budget) or daily_budget <= 0:
            raise HTTPException(status_code=400, detail="每日餐饮预算必须大于 0")
        monthly_budget = round(daily_budget * days_in_month, 2)
    else:
        monthly_budget = float(request.monthly_food_budget)
        if not math.isfinite(monthly_budget) or monthly_budget <= 0:
            raise HTTPException(status_code=400, detail="月餐饮预算必须大于 0")

    profile_result = handle_set_body_profile(
        {
            "gender": request.gender,
            "age": request.age,
            "height_cm": request.height_cm,
            "weight_kg": request.weight_kg,
            "activity_level": request.activity_level,
            "goal_mode": request.goal_mode,
        },
        user_id,
    )
    if profile_result.get("status") != "ok":
        raise HTTPException(
            status_code=400,
            detail=(
                profile_result.get("error")
                or profile_result.get("message")
                or "身体档案保存失败"
            ),
        )

    budget_args = {"monthly_food_budget": monthly_budget}
    if daily_budget is not None:
        budget_args["daily_food_budget"] = daily_budget
    budget_result = handle_set_budget(budget_args, user_id)
    if budget_result.get("status") != "ok":
        raise HTTPException(
            status_code=500,
            detail=(
                budget_result.get("error")
                or budget_result.get("message")
                or "月预算初始化失败"
            ),
        )

    print(
        f"[引导] 用户 {user_id} 已完成新手设置："
        f"每日预算 {budget_result.get('daily_food_budget')} 元"
        f"（月预算 {monthly_budget} 元），"
        f"每日热量目标 {profile_result['daily_kcal_target']} kcal"
    )
    try:
        save_dorm_profile(
            user_id,
            request.dorm_appliances,
            region=request.region,
        )
    except sqlite3.Error as exc:
        print(f"  [宿舍条件] 保存失败：{exc}")

    return {
        "status": "ok",
        "goal_mode": profile_result.get("goal_mode", request.goal_mode),
        "dorm_appliances": normalize_appliances(request.dorm_appliances),
        "daily_food_budget": budget_result.get("daily_food_budget"),
        "monthly_food_budget": monthly_budget,
    }


@app.post("/api/budget")
def update_budget(request: BudgetRequest) -> dict:
    """设置每日/月度餐饮预算或每日热量目标；只操作当前 user_id 的数据。"""
    user_id = (request.user_id or "default").strip() or "default"
    arguments = {}
    for field in (
        "daily_food_budget",
        "monthly_food_budget",
        "daily_kcal_target",
    ):
        value = getattr(request, field)
        if value is not None:
            arguments[field] = value

    if not arguments:
        raise HTTPException(
            status_code=400,
            detail="至少提供每日预算、月度预算或每日热量目标之一",
        )

    result = handle_set_budget(arguments, user_id)
    if result.get("status") != "ok":
        raise HTTPException(
            status_code=400,
            detail=result.get("error") or result.get("message") or "预算保存失败",
        )
    return result


@app.get("/api/goal-suggestion")
def goal_suggestion(user_id: str = "default") -> dict:
    """每日热量目标与餐饮预算的参考建议（只读，不调用大模型）。"""
    result = build_goal_suggestion(user_id)
    if result.get("status") != "ok":
        raise HTTPException(
            status_code=500,
            detail=result.get("message", "生成目标建议失败"),
        )
    return result


@app.post("/api/goal-mode")
def set_goal_mode(request: GoalModeRequest) -> dict:
    """切换减脂/增肌/保持，并按身体档案重新计算热量与三大营养素。"""
    user_id = (request.user_id or "default").strip() or "default"
    mode = str(request.goal_mode or "").strip().lower()
    if mode not in GOAL_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"goal_mode 可选：{', '.join(GOAL_MODES)}",
        )

    try:
        with closing(connect_db()) as conn, conn:
            ensure_budget_row(conn, user_id)
            budget = fetch_budget(conn, user_id)
            eer_kcal = float(budget["eer_kcal"] or 0)
            if eer_kcal <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="请先在引导页填写身体档案，再切换目标模式",
                )
            gender = (budget["gender"] or "female").strip().lower()
            if gender not in BASE_EER_KCAL:
                gender = "female"
            target, protein_ratio, fat_ratio, carb_ratio = compute_goal_targets(
                eer_kcal, gender, mode
            )
            protein_g = calculate_macro_grams(target, protein_ratio, 4)
            fat_g = calculate_macro_grams(target, fat_ratio, 9)
            carb_g = calculate_macro_grams(target, carb_ratio, 4)
            conn.execute(
                """
                UPDATE budgets
                SET goal_mode = ?, daily_kcal_target = ?,
                    protein_target_g = ?, fat_target_g = ?, carb_target_g = ?
                WHERE user_id = ?
                """,
                (mode, target, protein_g, fat_g, carb_g, user_id),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"切换目标模式失败: {exc}")

    print(
        f"  [目标模式] user={user_id}，{GOAL_MODES[mode]}，"
        f"热量={target} kcal，蛋白={protein_g}g，脂肪={fat_g}g，碳水={carb_g}g"
    )
    return {
        "status": "ok",
        "user_id": user_id,
        "goal_mode": mode,
        "goal_label": GOAL_MODES[mode],
        "daily_kcal_target": target,
        "protein_target_g": protein_g,
        "fat_target_g": fat_g,
        "carb_target_g": carb_g,
        "eer_kcal": eer_kcal,
    }


@app.post("/api/weight")
def log_weight(request: WeightRequest) -> dict:
    """记录今天的体重；同一天重复记录会覆盖。"""
    user_id = (request.user_id or "default").strip() or "default"
    try:
        weight = float(request.weight_kg)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="体重必须是数字")
    if not 25 <= weight <= 300:
        raise HTTPException(status_code=400, detail="体重需在 25-300 kg 之间")

    today = date.today().isoformat()
    logged_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with closing(connect_db()) as conn, conn:
            ensure_budget_row(conn, user_id)
            conn.execute(
                """
                INSERT INTO weight_logs
                    (user_id, weight_kg, log_date, logged_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (user_id, log_date) DO UPDATE SET
                    weight_kg = excluded.weight_kg,
                    logged_at = excluded.logged_at
                """,
                (user_id, round(weight, 1), today, logged_at),
            )
            conn.execute(
                "UPDATE budgets SET weight_kg = ? WHERE user_id = ?",
                (round(weight, 1), user_id),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"记录体重失败: {exc}")

    return {
        "status": "ok",
        "user_id": user_id,
        "date": today,
        "weight_kg": round(weight, 1),
        "logged_at": logged_at,
    }


@app.get("/api/weight")
def get_weight(user_id: str = "default", days: int = 30) -> dict:
    """最近一段时间的体重记录，用于个人页和趋势线。"""
    user_id = (user_id or "default").strip() or "default"
    days = max(7, min(365, int(days or 30)))
    start_date = (date.today() - timedelta(days=days - 1)).isoformat()
    try:
        with closing(connect_db()) as conn:
            ensure_budget_row(conn, user_id)
            rows = conn.execute(
                """
                SELECT id, weight_kg, log_date, logged_at
                FROM weight_logs
                WHERE user_id = ? AND log_date >= ?
                ORDER BY log_date
                """,
                (user_id, start_date),
            ).fetchall()
            budget = fetch_budget(conn, user_id)
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取体重失败: {exc}")

    logs = [
        {
            "id": row["id"],
            "date": row["log_date"],
            "weight_kg": round(float(row["weight_kg"]), 1),
            "logged_at": row["logged_at"],
        }
        for row in rows
    ]
    profile_weight = (
        round(float(budget["weight_kg"]), 1)
        if budget["weight_kg"] is not None
        else None
    )
    if logs:
        current = logs[-1]["weight_kg"]
        change = round(current - logs[0]["weight_kg"], 1)
    else:
        current = profile_weight
        change = None

    return {
        "status": "ok",
        "user_id": user_id,
        "current_weight_kg": current,
        "change_kg": change,
        "profile_weight_kg": profile_weight,
        "days": days,
        "logs": logs,
    }


@app.post("/api/diary")
def create_diary(request: DiaryRequest) -> dict:
    """仪式感记录：保存“吃了什么/感受”，写入 diary_logs。"""
    user_id = (request.user_id or "default").strip() or "default"
    if request.photo_id is not None:
        try:
            with closing(connect_db()) as conn:
                owned = photo_owned_by(conn, request.photo_id, user_id)
        except sqlite3.Error as exc:
            raise HTTPException(status_code=500, detail=f"读取图片失败: {exc}")
        if not owned:
            raise HTTPException(status_code=400, detail="照片不存在")
    result = handle_log_diary(
        {
            "content": request.content,
            "mood_tag": request.mood_tag,
            "related_food": request.related_food,
            "photo_id": request.photo_id,
        },
        user_id,
    )
    if result.get("status") != "ok":
        raise HTTPException(
            status_code=400,
            detail=result.get("error") or result.get("message") or "保存日记失败",
        )
    result["user_id"] = user_id
    result["photo_url"] = photo_url_for(request.photo_id, user_id)
    return result


def _meal_row(row: sqlite3.Row, user_id: str) -> dict:
    return {
        "id": row["id"],
        "food_name": row["food_name"],
        "amount_yuan": round(float(row["amount_yuan"]), 2) if row["amount_yuan"] is not None else None,
        "meal_type": row["meal_type"] or "",
        "kcal": int(row["kcal_estimate"] or 0),
        "protein_g": round(float(row["protein_g"] or 0), 1),
        "carb_g": round(float(row["carb_g"] or 0), 1),
        "fat_g": round(float(row["fat_g"] or 0), 1),
        "logged_at": row["logged_at"],
        "photo_url": photo_url_for(row["photo_id"], user_id),
        "estimate_source": row["estimate_source"] or "local",
        "estimate_confidence": row["estimate_confidence"],
        "estimate_low_kcal": row["estimate_low_kcal"],
        "estimate_high_kcal": row["estimate_high_kcal"],
        "estimate_note": row["estimate_note"],
        "portion_text": row["portion_text"],
        "quantity_g": round(float(row["quantity_g"]), 1) if row["quantity_g"] is not None else None,
    }


@app.get("/api/meals")
def list_meals(user_id: str = "default", day: str = "") -> dict:
    """某天的餐食记录，用于记录管理（编辑/删除）。"""
    user_id = (user_id or "default").strip() or "default"
    day = (day or "").strip() or date.today().isoformat()
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    try:
        with closing(connect_db()) as conn:
            rows = conn.execute(
                """
                SELECT id, food_name, amount_yuan, meal_type, kcal_estimate,
                       protein_g, carb_g, fat_g, logged_at, photo_id,
                       estimate_source, estimate_confidence,
                       estimate_low_kcal, estimate_high_kcal, estimate_note,
                       portion_text, quantity_g
                FROM meal_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) = ?
                ORDER BY logged_at, id
                """,
                (user_id, day),
            ).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取饮食记录失败: {exc}")
    return {
        "status": "ok",
        "user_id": user_id,
        "day": day,
        "meals": [_meal_row(row, user_id) for row in rows],
    }


@app.put("/api/meal/{meal_id}")
def update_meal(meal_id: int, request: MealUpdateRequest) -> dict:
    user_id = (request.user_id or "default").strip() or "default"
    name = (request.food_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="食物名称不能为空")
    if not 0 <= int(request.kcal_estimate) <= 5000:
        raise HTTPException(status_code=400, detail="热量需在 0-5000 kcal 之间")
    amount = request.amount_yuan
    if amount is not None and (not math.isfinite(float(amount)) or float(amount) < 0):
        raise HTTPException(status_code=400, detail="金额不能为负数")
    for value in (request.protein_g, request.carb_g, request.fat_g):
        if value is not None and (not math.isfinite(float(value)) or float(value) < 0):
            raise HTTPException(status_code=400, detail="营养素不能为负数")
    quantity_g = request.quantity_g
    if quantity_g is not None:
        try:
            quantity_g = float(quantity_g)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="克数必须是数字")
        if not 1 <= quantity_g <= 3000:
            raise HTTPException(status_code=400, detail="克数需在 1-3000g 之间")
        quantity_g = round(quantity_g, 1)
    try:
        with closing(connect_db()) as conn, conn:
            row = conn.execute(
                """
                SELECT id, quantity_g, estimate_low_kcal, estimate_high_kcal, portion_text
                FROM meal_logs WHERE id = ? AND user_id = ?
                """,
                (meal_id, user_id),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="这条饮食记录不存在")
            estimate_low = row["estimate_low_kcal"]
            estimate_high = row["estimate_high_kcal"]
            portion_text = row["portion_text"] if "portion_text" in row.keys() else None
            if quantity_g is not None and row["quantity_g"]:
                ratio = quantity_g / float(row["quantity_g"])
                if estimate_low is not None:
                    estimate_low = int(round(float(estimate_low) * ratio))
                if estimate_high is not None:
                    estimate_high = int(round(float(estimate_high) * ratio))
                portion_text = f"{quantity_g:g}g"
            conn.execute(
                """
                UPDATE meal_logs
                SET food_name = ?, amount_yuan = ?, meal_type = ?,
                    kcal_estimate = ?, protein_g = ?, carb_g = ?, fat_g = ?,
                    quantity_g = ?, estimate_low_kcal = ?, estimate_high_kcal = ?,
                    portion_text = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    name,
                    None if amount is None else round(float(amount), 2),
                    (request.meal_type or "").strip() or None,
                    int(request.kcal_estimate),
                    round(float(request.protein_g or 0), 1),
                    round(float(request.carb_g or 0), 1),
                    round(float(request.fat_g or 0), 1),
                    quantity_g,
                    estimate_low,
                    estimate_high,
                    portion_text,
                    meal_id,
                    user_id,
                ),
            )
            row = conn.execute(
                """
                SELECT id, food_name, amount_yuan, meal_type, kcal_estimate,
                       protein_g, carb_g, fat_g, logged_at, photo_id,
                       estimate_source, estimate_confidence, estimate_low_kcal,
                       estimate_high_kcal, estimate_note, portion_text, quantity_g
                FROM meal_logs WHERE id = ? AND user_id = ?
                """,
                (meal_id, user_id),
            ).fetchone()
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"修改饮食记录失败: {exc}")
    return {"status": "ok", "meal": _meal_row(row, user_id)}


@app.delete("/api/meal/{meal_id}")
def delete_meal(meal_id: int, user_id: str = "default") -> dict:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM meal_logs WHERE id = ? AND user_id = ?",
                (meal_id, user_id),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"删除饮食记录失败: {exc}")
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="这条饮食记录不存在")
    return {"status": "ok", "deleted": meal_id}


@app.put("/api/diary/{diary_id}")
def update_diary(diary_id: int, request: DiaryUpdateRequest) -> dict:
    user_id = (request.user_id or "default").strip() or "default"
    content = (request.content or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="记录内容不能为空")
    if len(content) > 5000:
        raise HTTPException(status_code=400, detail="记录内容最多 5000 字")
    mood = (request.mood_tag or "").strip()[:20] or None
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "UPDATE diary_logs SET content = ?, mood_tag = ? WHERE id = ? AND user_id = ?",
                (content, mood, diary_id, user_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="这条手记不存在")
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"修改手记失败: {exc}")
    return {"status": "ok", "id": diary_id, "content": content, "mood_tag": mood or "平常"}


@app.delete("/api/diary/{diary_id}")
def delete_diary(diary_id: int, user_id: str = "default") -> dict:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM diary_logs WHERE id = ? AND user_id = ?",
                (diary_id, user_id),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"删除手记失败: {exc}")
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="这条手记不存在")
    return {"status": "ok", "deleted": diary_id}


@app.get("/api/plans")
def list_plans(user_id: str = "default", day: str = "") -> dict:
    """某天的餐食计划，用于计划管理（编辑/删除）。"""
    user_id = (user_id or "default").strip() or "default"
    day = (day or "").strip() or date.today().isoformat()
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    try:
        with closing(connect_db()) as conn:
            rows = conn.execute(
                """
                SELECT id, food_name, amount_yuan, meal_type, kcal_estimate,
                       planned_date, status, created_at
                FROM meal_plans
                WHERE user_id = ? AND planned_date = ?
                ORDER BY id
                """,
                (user_id, day),
            ).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取计划失败: {exc}")
    return {
        "status": "ok",
        "user_id": user_id,
        "day": day,
        "plans": [
            {
                "id": row["id"],
                "food_name": row["food_name"],
                "amount_yuan": round(float(row["amount_yuan"]), 2) if row["amount_yuan"] is not None else None,
                "meal_type": row["meal_type"] or "",
                "kcal": int(row["kcal_estimate"] or 0),
                "planned_date": row["planned_date"],
                "status": row["status"],
                "created_at": row["created_at"],
            }
            for row in rows
        ],
    }


@app.put("/api/plan/{plan_id}")
def update_plan(plan_id: int, request: PlanUpdateRequest) -> dict:
    user_id = (request.user_id or "default").strip() or "default"
    name = (request.food_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="食物名称不能为空")
    try:
        datetime.strptime((request.planned_date or "").strip(), "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    status = request.status if request.status in ("pending", "eaten") else "pending"
    amount = request.amount_yuan
    if amount is not None and (not math.isfinite(float(amount)) or float(amount) < 0):
        raise HTTPException(status_code=400, detail="金额不能为负数")
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                """
                UPDATE meal_plans
                SET food_name = ?, amount_yuan = ?, meal_type = ?,
                    kcal_estimate = ?, planned_date = ?, status = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    name,
                    None if amount is None else round(float(amount), 2),
                    (request.meal_type or "").strip() or None,
                    max(0, min(5000, int(request.kcal_estimate))),
                    request.planned_date.strip(),
                    status,
                    plan_id,
                    user_id,
                ),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="这条计划不存在")
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"修改计划失败: {exc}")
    return {"status": "ok", "id": plan_id}


@app.delete("/api/plan/{plan_id}")
def delete_plan(plan_id: int, user_id: str = "default") -> dict:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM meal_plans WHERE id = ? AND user_id = ?",
                (plan_id, user_id),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"删除计划失败: {exc}")
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="这条计划不存在")
    return {"status": "ok", "deleted": plan_id}


@app.get("/api/diary")
def list_diary(user_id: str = "default", limit: int = 10) -> dict:
    """最近的仪式感记录。"""
    user_id = (user_id or "default").strip() or "default"
    limit = max(1, min(50, int(limit or 10)))
    try:
        with closing(connect_db()) as conn:
            rows = conn.execute(
                """
                SELECT id, content, mood_tag, photo_id, logged_at
                FROM diary_logs
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取日记失败: {exc}")

    return {
        "status": "ok",
        "user_id": user_id,
        "entries": [
            {
                "id": row["id"],
                "content": row["content"],
                "mood_tag": row["mood_tag"] or "平常",
                "photo_id": row["photo_id"],
                "photo_url": photo_url_for(row["photo_id"], user_id),
                "logged_at": row["logged_at"],
            }
            for row in rows
        ],
    }


@app.delete("/api/weight/{weight_id}")
def delete_weight(weight_id: int, user_id: str = "default") -> dict:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM weight_logs WHERE id = ? AND user_id = ?",
                (weight_id, user_id),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"删除体重记录失败: {exc}")
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="这条体重记录不存在")
    return {"status": "ok", "deleted": weight_id}


@app.put("/api/weight/{weight_id}")
def update_weight(weight_id: int, request: WeightUpdateRequest) -> dict:
    user_id = (request.user_id or "default").strip() or "default"
    try:
        weight = float(request.weight_kg)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="体重必须是数字")
    if not 25 <= weight <= 300:
        raise HTTPException(status_code=400, detail="体重需在 25-300kg 之间")
    try:
        datetime.strptime((request.log_date or "").strip(), "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "UPDATE weight_logs SET weight_kg = ?, log_date = ? WHERE id = ? AND user_id = ?",
                (round(weight, 1), request.log_date.strip(), weight_id, user_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="这条体重记录不存在")
    except HTTPException:
        raise
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="这个日期已经有体重记录了")
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"修改体重记录失败: {exc}")
    return {"status": "ok", "id": weight_id}


@app.get("/api/month-overview")
def month_overview(user_id: str = "default", month: str = "") -> dict:
    """某个月的每日热量/花费/餐数，用于月历和计划页。"""
    user_id = (user_id or "default").strip() or "default"
    month = (month or "").strip()
    if month:
        try:
            parsed = datetime.strptime(month, "%Y-%m")
        except ValueError:
            raise HTTPException(status_code=400, detail="month 格式应为 YYYY-MM")
    else:
        parsed = date.today().replace(day=1)

    year, month_no = parsed.year, parsed.month
    days_in_month = calendar.monthrange(year, month_no)[1]
    start_date = date(year, month_no, 1)
    end_date = date(year, month_no, days_in_month)
    summary = handle_today_summary(user_id)
    target_kcal = float(summary.get("target_kcal") or 0)
    daily_budget = float(summary.get("daily_food_budget") or 0)

    try:
        with closing(connect_db()) as conn:
            rows = conn.execute(
                """
                SELECT substr(logged_at, 1, 10) AS day,
                       COUNT(*) AS meal_count,
                       COALESCE(SUM(kcal_estimate), 0) AS kcal,
                       COALESCE(SUM(amount_yuan), 0) AS spend
                FROM meal_logs
                WHERE user_id = ?
                  AND substr(logged_at, 1, 10) BETWEEN ? AND ?
                GROUP BY day
                """,
                (user_id, start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取月历失败: {exc}")

    photo_map = {}
    try:
        with closing(connect_db()) as conn:
            photo_rows = conn.execute(
                """
                SELECT substr(logged_at, 1, 10) AS day, photo_id
                FROM meal_logs
                WHERE user_id = ?
                  AND photo_id IS NOT NULL
                  AND substr(logged_at, 1, 10) BETWEEN ? AND ?
                ORDER BY logged_at DESC, id DESC
                """,
                (user_id, start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
        for photo_row in photo_rows:
            photo_map.setdefault(photo_row["day"], photo_row["photo_id"])
    except sqlite3.Error:
        photo_map = {}

    day_map = {row["day"]: row for row in rows}
    days = []
    for day_no in range(1, days_in_month + 1):
        current = date(year, month_no, day_no)
        row = day_map.get(current.isoformat())
        meal_count = int(row["meal_count"]) if row else 0
        kcal = int(round(float(row["kcal"]))) if row else 0
        spend = round(float(row["spend"]), 2) if row else 0.0
        if meal_count == 0:
            status = "empty"
        else:
            kcal_ok = target_kcal <= 0 or kcal <= target_kcal
            spend_ok = daily_budget <= 0 or spend <= daily_budget
            kcal_near = target_kcal <= 0 or kcal <= target_kcal * 1.1
            spend_near = daily_budget <= 0 or spend <= daily_budget * 1.15
            if kcal_ok and spend_ok:
                status = "good"
            elif kcal_near and spend_near:
                status = "near"
            else:
                status = "over"
        days.append(
            {
                "date": current.isoformat(),
                "day": day_no,
                "weekday": (current.weekday() + 1) % 7,
                "kcal": kcal,
                "spend": spend,
                "meal_count": meal_count,
                "status": status,
                "photo_url": photo_url_for(photo_map.get(current.isoformat()), user_id),
            }
        )

    return {
        "status": "ok",
        "user_id": user_id,
        "month": f"{year:04d}-{month_no:02d}",
        "days": days,
        "target_kcal": target_kcal,
        "daily_food_budget": daily_budget,
        "goal_mode": summary.get("goal_mode", "fat_loss"),
        "goal_label": summary.get("goal_label", "减脂"),
        "today": date.today().isoformat(),
    }


PHOTO_MAX_BYTES = 5 * 1024 * 1024
PHOTO_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}
PHOTO_DATA_PATTERN = re.compile(
    r"^data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=\s]+)$"
)


def photo_url_for(photo_id: int | None, user_id: str) -> str | None:
    if photo_id is None:
        return None
    return f"/api/photo/{int(photo_id)}?user_id={urllib.parse.quote(user_id)}"


def photo_owned_by(conn: sqlite3.Connection, photo_id: int, user_id: str) -> bool:
    row = conn.execute(
        "SELECT user_id FROM photos WHERE id = ?",
        (int(photo_id),),
    ).fetchone()
    return bool(row and row["user_id"] == user_id)


@app.post("/api/photo")
def upload_photo(request: PhotoRequest) -> dict:
    """接收 data URL 图片，存到本地 uploads/，按用户隔离。"""
    user_id = (request.user_id or "default").strip() or "default"
    match = PHOTO_DATA_PATTERN.match((request.data or "").strip())
    if not match:
        raise HTTPException(
            status_code=400,
            detail="只支持 jpg/png/webp 图片的 data URL",
        )
    content_type = match.group(1)
    payload = re.sub(r"\s+", "", match.group(2))
    try:
        raw = base64.b64decode(payload, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="图片数据无法解析")
    if not raw:
        raise HTTPException(status_code=400, detail="图片为空")
    if len(raw) > PHOTO_MAX_BYTES:
        raise HTTPException(status_code=413, detail="图片不能超过 5MB")

    extension = PHOTO_TYPES[content_type]
    filename = f"{uuid.uuid4().hex}.{extension}"
    path = UPLOAD_DIR / filename
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO photos
                    (user_id, filename, content_type, byte_size, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, filename, content_type, len(raw), created_at),
            )
            photo_id = cursor.lastrowid
        path.write_bytes(raw)
    except (sqlite3.Error, OSError) as exc:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail=f"保存图片失败: {exc}")

    return {
        "status": "ok",
        "photo_id": photo_id,
        "user_id": user_id,
        "content_type": content_type,
        "byte_size": len(raw),
        "url": photo_url_for(photo_id, user_id),
    }


@app.get("/api/photo/{photo_id}")
def get_photo(photo_id: int, user_id: str = "default") -> FileResponse:
    """按用户身份读取照片，避免拿到别的用户的图片。"""
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn:
            row = conn.execute(
                "SELECT user_id, filename, content_type FROM photos WHERE id = ?",
                (int(photo_id),),
            ).fetchone()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取图片失败: {exc}")

    if not row or row["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="图片不存在")
    path = UPLOAD_DIR / row["filename"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="图片文件不存在")
    return FileResponse(
        path,
        media_type=row["content_type"],
        headers={"Cache-Control": "private, max-age=86400"},
    )


EXERCISE_METS = {
    "力量": 5.0,
    "跑": 8.3,
    "快走": 4.3,
    "走": 3.5,
    "瑜伽": 2.5,
    "球": 6.0,
    "拉伸": 2.0,
}


def exercise_met(name: str) -> float:
    text = str(name or "")
    for keyword, met in EXERCISE_METS.items():
        if keyword in text:
            return met
    return 5.0


def estimate_exercise_calories(
    name: str, duration_min: int | None, weight_kg: float
) -> int:
    if not duration_min or duration_min <= 0:
        return 0
    met = exercise_met(name)
    return int(round(met * 3.5 * max(weight_kg, 30) / 200 * duration_min))


def _exercise_entry(row: sqlite3.Row, user_id: str) -> dict:
    return {
        "id": row["id"],
        "exercise": row["exercise"],
        "duration_min": row["duration_min"],
        "sets": int(row["sets"] or 0),
        "reps": int(row["reps"] or 0),
        "load_kg": round(float(row["load_kg"]), 1) if row["load_kg"] is not None else None,
        "calories_kcal": int(row["calories_kcal"] or 0),
        "feeling": row["feeling"],
        "logged_at": row["logged_at"],
        "photo_url": photo_url_for(row["photo_id"], user_id),
    }


@app.post("/api/exercise")
def log_exercise(request: ExerciseRequest) -> dict:
    """记录一次运动：练了什么、多久、练完的感受。"""
    user_id = (request.user_id or "default").strip() or "default"
    exercise = (request.exercise or "").strip()
    if not exercise:
        raise HTTPException(status_code=400, detail="先写一下练了什么")
    if len(exercise) > 80:
        raise HTTPException(status_code=400, detail="运动名称太长了")
    duration = request.duration_min
    if duration is not None:
        if not 0 <= int(duration) <= 600:
            raise HTTPException(status_code=400, detail="时长需在 0-600 分钟之间")
    sets = request.sets
    if sets is not None and not 0 <= int(sets) <= 100:
        raise HTTPException(status_code=400, detail="组数需在 0-100 之间")
    reps = request.reps
    if reps is not None and not 0 <= int(reps) <= 1000:
        raise HTTPException(status_code=400, detail="每组次数需在 0-1000 之间")
    load = request.load_kg
    if load is not None and (not math.isfinite(float(load)) or float(load) < 0):
        raise HTTPException(status_code=400, detail="负重不能为负数")
    feeling = (request.feeling or "").strip() or None
    if feeling and len(feeling) > 500:
        raise HTTPException(status_code=400, detail="感受最多 500 字")
    photo_id = request.photo_id
    logged_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    weight_kg = 60.0
    try:
        with closing(connect_db()) as conn:
            ensure_budget_row(conn, user_id)
            budget = fetch_budget(conn, user_id)
            if budget and "weight_kg" in budget.keys() and budget["weight_kg"]:
                weight_kg = float(budget["weight_kg"])
    except Exception:
        pass
    if (duration is None or int(duration) == 0) and sets and reps:
        # 没有填时长时，按力量训练 1 组约 1.5 分钟做一个保守估算。
        duration = max(5, int(round(float(sets) * 1.5)))
    calories = estimate_exercise_calories(exercise, duration, weight_kg)

    try:
        with closing(connect_db()) as conn, conn:
            if photo_id is not None and not photo_owned_by(conn, photo_id, user_id):
                raise HTTPException(status_code=400, detail="照片不存在")
            cursor = conn.execute(
                """
                INSERT INTO exercise_logs
                    (user_id, exercise, duration_min, sets, reps, load_kg,
                     calories_kcal, feeling, logged_at, photo_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    exercise,
                    duration,
                    None if sets is None else int(sets),
                    None if reps is None else int(reps),
                    None if load is None else round(float(load), 1),
                    calories,
                    feeling,
                    logged_at,
                    photo_id,
                ),
            )
            entry = {
                "id": cursor.lastrowid,
                "exercise": exercise,
                "duration_min": duration,
                "sets": int(sets or 0),
                "reps": int(reps or 0),
                "load_kg": None if load is None else round(float(load), 1),
                "calories_kcal": calories,
                "feeling": feeling,
                "logged_at": logged_at,
                "photo_url": photo_url_for(photo_id, user_id),
            }
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"运动记录保存失败: {exc}")

    return {"status": "ok", "user_id": user_id, **entry}


@app.get("/api/exercise")
def list_exercise(user_id: str = "default", limit: int = 8) -> dict:
    """最近的运动会记录，供手记页展示。"""
    user_id = (user_id or "default").strip() or "default"
    try:
        limit = max(1, min(int(limit), 30))
    except (TypeError, ValueError):
        limit = 8
    try:
        with closing(connect_db()) as conn:
            rows = conn.execute(
                """
                SELECT id, exercise, duration_min, sets, reps, load_kg,
                       calories_kcal, feeling, logged_at, photo_id
                FROM exercise_logs
                WHERE user_id = ?
                ORDER BY logged_at DESC, id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
            today = date.today().isoformat()
            today_count = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM exercise_logs
                WHERE user_id = ? AND substr(logged_at, 1, 10) = ?
                """,
                (user_id, today),
            ).fetchone()["total"]
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取运动记录失败: {exc}")

    return {
        "status": "ok",
        "user_id": user_id,
        "entries": [_exercise_entry(row, user_id) for row in rows],
        "today_count": int(today_count or 0),
    }


@app.post("/api/dorm-custom-recipe")
def create_dorm_custom_recipe(request: DormCustomRecipeRequest) -> dict:
    """保存用户手动导入的宿舍食谱（来自短视频文案/链接/截图）。"""
    user_id = (request.user_id or "default").strip() or "default"
    name = (request.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="食谱名称不能为空")
    if len(name) > 60:
        raise HTTPException(status_code=400, detail="食谱名称最多 60 个字")
    cuisine = request.cuisine if request.cuisine in ("chinese", "western") else "chinese"
    cost = request.cost_yuan
    if cost is not None and (not math.isfinite(float(cost)) or float(cost) < 0):
        raise HTTPException(status_code=400, detail="成本不能为负数")
    kcal = request.kcal
    if kcal is not None and not 0 <= int(kcal) <= 3000:
        raise HTTPException(status_code=400, detail="热量需在 0-3000 kcal 之间")
    macros = {}
    for field, value in (
        ("protein_g", request.protein_g),
        ("carb_g", request.carb_g),
        ("fat_g", request.fat_g),
    ):
        if value is not None and (not math.isfinite(float(value)) or float(value) < 0):
            raise HTTPException(status_code=400, detail="营养素不能为负数")
        macros[field] = None if value is None else round(float(value), 1)
    tools = normalize_appliances(request.tools)
    steps = [
        str(step).strip()
        for step in (request.steps or [])
        if str(step).strip()
    ][:20]
    for step in steps:
        if len(step) > 500:
            raise HTTPException(status_code=400, detail="单条步骤最多 500 字")
    source = (request.source or "").strip()[:500] or None
    storage_fridge = (request.storage_fridge or "").strip()[:200] or "冷藏 1 天，复热彻底。"
    storage_no_fridge = (request.storage_no_fridge or "").strip()[:200] or "现做现吃，无冰箱不留到下一餐。"
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO dorm_custom_recipes
                    (user_id, name, cuisine, cost_yuan, kcal, protein_g, carb_g,
                     fat_g, tools, steps, storage_fridge, storage_no_fridge,
                     source, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    name,
                    cuisine,
                    None if cost is None else round(float(cost), 2),
                    None if kcal is None else int(kcal),
                    macros["protein_g"],
                    macros["carb_g"],
                    macros["fat_g"],
                    json.dumps(tools, ensure_ascii=False),
                    json.dumps(steps, ensure_ascii=False),
                    storage_fridge,
                    storage_no_fridge,
                    source,
                    created_at,
                ),
            )
            recipe_id = cursor.lastrowid
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"导入食谱失败: {exc}")

    recipes = [item for item in _dorm_custom_recipes(user_id) if item["id"] == f"custom-{recipe_id}"]
    return {
        "status": "ok",
        "user_id": user_id,
        "recipe": public_dorm_recipe(recipes[0]) if recipes else None,
    }


@app.get("/api/dorm-custom-recipes")
def list_dorm_custom_recipes(user_id: str = "default") -> dict:
    recipes = _dorm_custom_recipes(user_id)
    return {
        "status": "ok",
        "user_id": (user_id or "default").strip() or "default",
        "recipes": [public_dorm_recipe(item) for item in recipes],
    }


@app.delete("/api/dorm-custom-recipe/{recipe_id}")
def delete_dorm_custom_recipe(recipe_id: str, user_id: str = "default") -> dict:
    user_id = (user_id or "default").strip() or "default"
    raw_id = (recipe_id or "").replace("custom-", "").strip()
    if not raw_id.isdigit():
        raise HTTPException(status_code=400, detail="食谱编号不正确")
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM dorm_custom_recipes WHERE id = ? AND user_id = ?",
                (int(raw_id), user_id),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"删除食谱失败: {exc}")
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="食谱不存在")
    return {"status": "ok", "deleted": int(raw_id)}


@app.post("/api/dorm-suggest")
def dorm_suggest(request: DormSuggestRequest) -> dict:
    """用用户自己的 DeepSeek Key 生成一道符合宿舍条件的食谱（不落库）。"""
    user_id = (request.user_id or "default").strip() or "default"
    api_key = request.api_key.get_secret_value().strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="需要先填写你自己的 DeepSeek API Key")
    cuisine = request.cuisine if request.cuisine in ("chinese", "western") else "chinese"
    profile = get_dorm_profile(user_id)
    available = set(profile["appliances"])
    region = normalize_dorm_region(profile.get("region"))
    price_factor = DORM_REGIONS[region]
    summary = handle_today_summary(user_id)
    budget = float(summary.get("daily_food_budget") or 0)
    season, season_label = current_season()
    tool_labels = [DORM_APPLIANCES[key] for key in profile["appliances"]] or ["无工具"]
    existing_names = [item["name"] for item in DORM_RECIPES[:30]]
    style = "中式，可以带一点养生思路" if cuisine == "chinese" else "西式、简单"
    prompt = (
        "你是宿舍减脂餐食谱助手。请生成 1 道适合中国大学宿舍的减脂餐。"
        f"菜系：{style}。季节：{season_label}。地区：{region}，价格按该地区参考。"
        f"可用工具：{'、'.join(tool_labels)}。每日餐饮预算：{budget:g} 元。"
        "只能使用可用工具；没有工具时必须是免开火方案。"
        "食材要常见、成本不超预算的 80%；做法必须安全，生肉/蛋要彻底加热。"
        "不要重复这些已有菜名：" + "、".join(existing_names[:20]) + "。"
        "只输出一个 JSON 对象，不要 markdown，字段："
        '{"name":"菜名","cuisine":"chinese 或 western","tags":["高蛋白"],'
        '"cost_yuan":10,"kcal":350,"protein_g":25,"carb_g":35,"fat_g":10,'
        '"time_min":15,"tools":["electric_pot"],"steps":["步骤1","步骤2"],'
        '"storage_fridge":"冷藏 1 天","storage_no_fridge":"现做现吃"}。'
        "tools 只能从这些键里选：" + "、".join(profile["appliances"]) + "；没有工具就空数组。"
    )
    try:
        client = get_client(api_key)
        response = client.chat.completions.create(
            model=MODEL,
            messages=[
                {
                    "role": "system",
                    "content": "你只输出合法 JSON，不输出解释或 markdown。",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.8,
        )
        content = response.choices[0].message.content or ""
    except Exception as exc:
        http_error = deepseek_error_to_http(exc)
        if http_error.status_code == 502:
            http_error.detail = f"AI 生成失败：{exc}"
        raise http_error from exc

    text = str(content).replace("```json", "").replace("```", "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise HTTPException(status_code=502, detail="AI 没有返回可用食谱，再试一次")
    try:
        recipe = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="AI 返回的食谱格式不对，再试一次")

    name = str(recipe.get("name") or "").strip()[:60]
    if not name:
        raise HTTPException(status_code=502, detail="AI 没有生成菜名，再试一次")
    tools = normalize_appliances(recipe.get("tools") or [])
    tools = [tool for tool in tools if tool in available]
    steps = [str(step).strip() for step in (recipe.get("steps") or []) if str(step).strip()][:12]
    if not steps:
        steps = ["按 AI 建议的步骤完成。"]
    try:
        cost = max(0.0, float(recipe.get("cost_yuan") or 0))
        kcal = max(0, int(float(recipe.get("kcal") or 0)))
        protein = max(0.0, float(recipe.get("protein_g") or 0))
        carb = max(0.0, float(recipe.get("carb_g") or 0))
        fat = max(0.0, float(recipe.get("fat_g") or 0))
        time_min = max(1, min(int(float(recipe.get("time_min") or 15)), 120))
    except (TypeError, ValueError):
        raise HTTPException(status_code=502, detail="AI 返回的营养数字不对，再试一次")

    generated = {
        "id": "ai-preview",
        "name": name,
        "cuisine": "western" if recipe.get("cuisine") == "western" else "chinese",
        "tags": ["AI 生成"] + [str(tag)[:12] for tag in (recipe.get("tags") or [])][:3],
        "cost_yuan": round(cost, 1),
        "base_cost_yuan": round(cost, 1),
        "kcal": kcal,
        "protein_g": round(protein, 1),
        "carb_g": round(carb, 1),
        "fat_g": round(fat, 1),
        "time_min": time_min,
        "tools": tools,
        "tool_labels": [DORM_APPLIANCES[key] for key in tools],
        "steps": steps,
        "storage_fridge": str(recipe.get("storage_fridge") or "冷藏 1 天，复热彻底。")[:200],
        "storage_no_fridge": str(recipe.get("storage_no_fridge") or "现做现吃，无冰箱不留到下一餐。")[:200],
        "source": "AI 生成 · DeepSeek",
        "custom": False,
    }
    return {
        "status": "ok",
        "user_id": user_id,
        "region": region,
        "region_label": region,
        "price_factor": price_factor,
        "budget": round(budget, 2),
        "recipe": generated,
    }


def _community_payload(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "school": row["school"],
        "description": row["description"] or "",
        "member_count": int(row["member_count"] or 0),
        "joined": bool(row["joined"]),
        "created_at": row["created_at"],
    }


COMMUNITY_SELECT = """
    SELECT c.id, c.name, c.school, c.description, c.created_at,
           (SELECT COUNT(*) FROM community_members m
            WHERE m.community_id = c.id) AS member_count,
           EXISTS(SELECT 1 FROM community_members me
                  WHERE me.community_id = c.id AND me.user_id = ?) AS joined
    FROM communities c
"""


def _get_community(conn: sqlite3.Connection, community_id: int, user_id: str):
    return conn.execute(
        COMMUNITY_SELECT + " WHERE c.id = ?",
        (user_id, community_id),
    ).fetchone()


@app.get("/api/communities")
def list_communities(user_id: str = "default", query: str = "") -> dict:
    """搜索学校社群；不带 query 时返回人最多的社群。"""
    user_id = (user_id or "default").strip() or "default"
    keyword = (query or "").strip()[:60]
    like = f"%{keyword}%"
    try:
        with closing(connect_db()) as conn:
            if keyword:
                rows = conn.execute(
                    COMMUNITY_SELECT
                    + """
                    WHERE c.name LIKE ? OR c.school LIKE ? OR c.description LIKE ?
                    ORDER BY member_count DESC, c.id DESC
                    LIMIT 30
                    """,
                    (user_id, like, like, like),
                ).fetchall()
            else:
                rows = conn.execute(
                    COMMUNITY_SELECT
                    + " ORDER BY member_count DESC, c.id DESC LIMIT 30",
                    (user_id,),
                ).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取社群失败: {exc}")
    return {
        "status": "ok",
        "user_id": user_id,
        "query": keyword,
        "communities": [_community_payload(row) for row in rows],
    }


@app.get("/api/communities/mine")
def my_communities(user_id: str = "default") -> dict:
    """我加入的学校社群。"""
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn:
            rows = conn.execute(
                COMMUNITY_SELECT
                + """
                JOIN community_members mine ON mine.community_id = c.id
                WHERE mine.user_id = ?
                ORDER BY mine.joined_at DESC
                """,
                (user_id, user_id),
            ).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取我的社群失败: {exc}")
    return {
        "status": "ok",
        "user_id": user_id,
        "communities": [_community_payload(row) for row in rows],
    }


@app.post("/api/communities")
def create_community(request: CommunityCreateRequest) -> dict:
    """创建学校社群，创建者自动加入。"""
    user_id = (request.user_id or "default").strip() or "default"
    name = (request.name or "").strip()
    school = (request.school or "").strip()
    description = (request.description or "").strip() or None
    if not name or not school:
        raise HTTPException(status_code=400, detail="社群名称和学校/校区都要填")
    if len(name) > 40 or len(school) > 40:
        raise HTTPException(status_code=400, detail="社群名称和学校最多 40 个字")
    if description and len(description) > 200:
        raise HTTPException(status_code=400, detail="简介最多 200 个字")
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with closing(connect_db()) as conn, conn:
            exists = conn.execute(
                "SELECT id FROM communities WHERE school = ? AND name = ?",
                (school, name),
            ).fetchone()
            if exists:
                raise HTTPException(status_code=409, detail="这个学校已经有同名社群了")
            cursor = conn.execute(
                """
                INSERT INTO communities
                    (name, school, description, created_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, school, description, user_id, created_at),
            )
            community_id = cursor.lastrowid
            conn.execute(
                """
                INSERT OR IGNORE INTO community_members
                    (community_id, user_id, joined_at)
                VALUES (?, ?, ?)
                """,
                (community_id, user_id, created_at),
            )
            row = _get_community(conn, community_id, user_id)
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"创建社群失败: {exc}")
    return {"status": "ok", "community": _community_payload(row)}


@app.post("/api/communities/{community_id}/join")
def join_community(community_id: int, request: CommunityMemberRequest) -> dict:
    user_id = (request.user_id or "default").strip() or "default"
    joined_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with closing(connect_db()) as conn, conn:
            row = _get_community(conn, community_id, user_id)
            if not row:
                raise HTTPException(status_code=404, detail="社群不存在")
            conn.execute(
                """
                INSERT OR IGNORE INTO community_members
                    (community_id, user_id, joined_at)
                VALUES (?, ?, ?)
                """,
                (community_id, user_id, joined_at),
            )
            row = _get_community(conn, community_id, user_id)
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"加入社群失败: {exc}")
    return {"status": "ok", "community": _community_payload(row)}


@app.post("/api/communities/{community_id}/leave")
def leave_community(community_id: int, request: CommunityMemberRequest) -> dict:
    user_id = (request.user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn, conn:
            row = _get_community(conn, community_id, user_id)
            if not row:
                raise HTTPException(status_code=404, detail="社群不存在")
            conn.execute(
                "DELETE FROM community_members WHERE community_id = ? AND user_id = ?",
                (community_id, user_id),
            )
            row = _get_community(conn, community_id, user_id)
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"退出社群失败: {exc}")
    return {"status": "ok", "community": _community_payload(row)}


FAT_LOSS_GROUPBUY_KEYWORDS = (
    "减脂", "增肌", "减肥", "健身", "运动", "跑步", "瘦", "健康", "低卡",
    "无糖", "低脂", "蛋白", "代餐", "轻食", "沙拉", "食材", "食堂",
    "早餐", "午餐", "晚餐", "加餐", "餐", "饭", "菜", "食谱", "做饭",
    "体重", "步数", "鸡胸", "鸡腿", "牛肉", "鱼", "虾", "蛋", "牛奶", "酸奶", "豆奶",
    "豆浆", "豆腐", "燕麦", "全麦", "面包", "蔬菜", "水果", "苹果",
    "香蕉", "橙", "莓", "玉米", "红薯", "紫薯", "坚果", "咖啡", "茶",
    "哑铃", "弹力带", "体重秤", "空气炸锅", "电煮锅", "饭盒", "运动服",
    "运动鞋", "瑜伽垫", "跳绳",
)


def is_fat_loss_groupbuy(item: str, content: str) -> bool:
    text = f"{item} {content}".lower()
    return any(keyword.lower() in text for keyword in FAT_LOSS_GROUPBUY_KEYWORDS)


def _community_post_payload(row: sqlite3.Row, user_id: str) -> dict:
    return {
        "id": row["id"],
        "community_id": row["community_id"],
        "post_type": row["post_type"],
        "content": row["content"],
        "item": row["item"] or "",
        "price": round(float(row["price"]), 2) if row["price"] is not None else None,
        "deadline": row["deadline"] or "",
        "created_at": row["created_at"],
        "is_mine": row["user_id"] == user_id,
        "author": "我" if row["user_id"] == user_id else "社群成员",
        "comment_count": int(row["comment_count"] or 0) if "comment_count" in row.keys() else 0,
        "photo_url": photo_url_for(row["photo_id"], user_id) if "photo_id" in row.keys() else None,
    }


@app.get("/api/communities/{community_id}/posts")
def list_community_posts(community_id: int, user_id: str = "default") -> dict:
    """社群动态/拼单；只有加入社群后可见。"""
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn:
            member = conn.execute(
                "SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?",
                (community_id, user_id),
            ).fetchone()
            if not member:
                raise HTTPException(status_code=403, detail="先加入社群才能查看动态")
            rows = conn.execute(
                """
                SELECT p.id, p.community_id, p.user_id, p.post_type, p.content,
                       p.item, p.price, p.deadline, p.photo_id, p.created_at,
                       (SELECT COUNT(*) FROM community_post_comments c
                        WHERE c.post_id = p.id) AS comment_count
                FROM community_posts p
                WHERE p.community_id = ?
                ORDER BY p.id DESC
                LIMIT 50
                """,
                (community_id,),
            ).fetchall()
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取社群动态失败: {exc}")
    return {
        "status": "ok",
        "community_id": community_id,
        "posts": [_community_post_payload(row, user_id) for row in rows],
    }


@app.post("/api/communities/{community_id}/posts")
def create_community_post(community_id: int, request: CommunityPostRequest) -> dict:
    user_id = (request.user_id or "default").strip() or "default"
    post_type = request.post_type if request.post_type in ("post", "groupbuy") else "post"
    content = (request.content or "").strip()
    item = (request.item or "").strip()
    if post_type == "post" and not content:
        raise HTTPException(status_code=400, detail="动态内容不能为空")
    if post_type == "groupbuy" and not (item or content):
        raise HTTPException(status_code=400, detail="拼单至少写一下物品或说明")
    if post_type == "groupbuy" and not is_fat_loss_groupbuy(item, content):
        raise HTTPException(
            status_code=400,
            detail="拼单只能发布减脂相关的食材、低卡食品、健身用品或健康餐",
        )
    if (
        post_type == "post"
        and request.photo_id is not None
        and not is_fat_loss_groupbuy(item, content)
    ):
        raise HTTPException(
            status_code=400,
            detail="带照片的聊天/经验需要和减脂、饮食或运动相关，并写一句说明",
        )
    if len(content) > 500 or len(item) > 80:
        raise HTTPException(status_code=400, detail="内容太长了")
    price = request.price
    if price is not None and (not math.isfinite(float(price)) or float(price) < 0):
        raise HTTPException(status_code=400, detail="价格不能为负数")
    deadline = (request.deadline or "").strip()[:80] or None
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with closing(connect_db()) as conn, conn:
            member = conn.execute(
                "SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?",
                (community_id, user_id),
            ).fetchone()
            if not member:
                raise HTTPException(status_code=403, detail="先加入社群才能发帖")
            if request.photo_id is not None and not photo_owned_by(
                conn, request.photo_id, user_id
            ):
                raise HTTPException(status_code=400, detail="照片不存在")
            cursor = conn.execute(
                """
                INSERT INTO community_posts
                    (community_id, user_id, post_type, content, item, price,
                     deadline, photo_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    community_id,
                    user_id,
                    post_type,
                    content or item,
                    item or None,
                    None if price is None else round(float(price), 2),
                    deadline,
                    request.photo_id,
                    created_at,
                ),
            )
            row = conn.execute(
                """
                SELECT p.id, p.community_id, p.user_id, p.post_type, p.content,
                       p.item, p.price, p.deadline, p.photo_id, p.created_at,
                       (SELECT COUNT(*) FROM community_post_comments c
                        WHERE c.post_id = p.id) AS comment_count
                FROM community_posts p WHERE p.id = ?
                """,
                (cursor.lastrowid,),
            ).fetchone()
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"发布失败: {exc}")
    return {"status": "ok", "post": _community_post_payload(row, user_id)}


@app.delete("/api/community-posts/{post_id}")
def delete_community_post(post_id: int, user_id: str = "default") -> dict:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM community_posts WHERE id = ? AND user_id = ?",
                (post_id, user_id),
            )
            conn.execute(
                "DELETE FROM community_post_comments WHERE post_id = ?",
                (post_id,),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"删除动态失败: {exc}")
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="这条动态不存在或不是你的")
    return {"status": "ok", "deleted": post_id}


def _comment_payload(row: sqlite3.Row, user_id: str) -> dict:
    return {
        "id": row["id"],
        "post_id": row["post_id"],
        "content": row["content"],
        "created_at": row["created_at"],
        "is_mine": row["user_id"] == user_id,
        "author": "我" if row["user_id"] == user_id else "社群成员",
    }


@app.get("/api/community-posts/{post_id}/comments")
def list_community_comments(post_id: int, user_id: str = "default") -> dict:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn:
            post = conn.execute(
                "SELECT community_id FROM community_posts WHERE id = ?", (post_id,)
            ).fetchone()
            if not post:
                raise HTTPException(status_code=404, detail="动态不存在")
            member = conn.execute(
                "SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?",
                (post["community_id"], user_id),
            ).fetchone()
            if not member:
                raise HTTPException(status_code=403, detail="先加入社群才能聊天")
            rows = conn.execute(
                """
                SELECT id, post_id, user_id, content, created_at
                FROM community_post_comments
                WHERE post_id = ?
                ORDER BY id
                LIMIT 100
                """,
                (post_id,),
            ).fetchall()
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取回复失败: {exc}")
    return {
        "status": "ok",
        "post_id": post_id,
        "comments": [_comment_payload(row, user_id) for row in rows],
    }


@app.post("/api/community-posts/{post_id}/comments")
def create_community_comment(post_id: int, request: CommunityCommentRequest) -> dict:
    user_id = (request.user_id or "default").strip() or "default"
    content = (request.content or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="回复内容不能为空")
    if len(content) > 300:
        raise HTTPException(status_code=400, detail="回复最多 300 字")
    created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with closing(connect_db()) as conn, conn:
            post = conn.execute(
                "SELECT community_id FROM community_posts WHERE id = ?", (post_id,)
            ).fetchone()
            if not post:
                raise HTTPException(status_code=404, detail="动态不存在")
            member = conn.execute(
                "SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?",
                (post["community_id"], user_id),
            ).fetchone()
            if not member:
                raise HTTPException(status_code=403, detail="先加入社群才能聊天")
            cursor = conn.execute(
                """
                INSERT INTO community_post_comments
                    (post_id, user_id, content, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (post_id, user_id, content, created_at),
            )
            row = conn.execute(
                "SELECT id, post_id, user_id, content, created_at FROM community_post_comments WHERE id = ?",
                (cursor.lastrowid,),
            ).fetchone()
    except HTTPException:
        raise
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"回复失败: {exc}")
    return {"status": "ok", "comment": _comment_payload(row, user_id)}


@app.delete("/api/community-comments/{comment_id}")
def delete_community_comment(comment_id: int, user_id: str = "default") -> dict:
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM community_post_comments WHERE id = ? AND user_id = ?",
                (comment_id, user_id),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"删除回复失败: {exc}")
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="这条回复不存在或不是你的")
    return {"status": "ok", "deleted": comment_id}


@app.get("/api/export")
def export_user_data(user_id: str = "default") -> dict:
    """导出当前用户的数据为 JSON，用于本地备份。"""
    user_id = (user_id or "default").strip() or "default"
    tables = [
        ("budgets", "user_id"),
        ("meal_logs", "user_id"),
        ("meal_plans", "user_id"),
        ("diary_logs", "user_id"),
        ("weight_logs", "user_id"),
        ("exercise_logs", "user_id"),
        ("dorm_profiles", "user_id"),
        ("dorm_custom_recipes", "user_id"),
        ("scene_schedules", "user_id"),
    ]
    data = {}
    try:
        with closing(connect_db()) as conn:
            for table, column in tables:
                rows = conn.execute(
                    f"SELECT * FROM {table} WHERE {column} = ?", (user_id,)
                ).fetchall()
                data[table] = [dict(row) for row in rows]
            data["photos"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, filename, content_type, byte_size, created_at FROM photos WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
            ]
            data["communities_created"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, name, school, description, created_at FROM communities WHERE created_by = ?",
                    (user_id,),
                ).fetchall()
            ]
            data["community_memberships"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT community_id, joined_at FROM community_members WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
            ]
            data["community_posts"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, community_id, post_type, content, item, price, deadline, photo_id, created_at FROM community_posts WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
            ]
            data["community_comments"] = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, post_id, content, created_at FROM community_post_comments WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
            ]
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"导出数据失败: {exc}")
    return {
        "status": "ok",
        "user_id": user_id,
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data": data,
    }


@app.get("/api/dorm-profile")
def dorm_profile(user_id: str = "default") -> dict:
    """读取用户的宿舍做饭条件。"""
    return {"status": "ok", **get_dorm_profile(user_id)}


@app.post("/api/dorm-profile")
def update_dorm_profile(request: DormProfileRequest) -> dict:
    """保存宿舍条件（是否有冰箱/空气炸锅/电煮锅等）。"""
    user_id = (request.user_id or "default").strip() or "default"
    return save_dorm_profile(
        user_id,
        request.appliances,
        request.note,
        request.region,
    )


@app.get("/api/dorm-meals")
def dorm_meals(user_id: str = "default") -> dict:
    """按宿舍条件、每日预算和季节返回减脂餐与当季水果。"""
    result = build_dorm_meals(user_id)
    if result.get("status") != "ok":
        raise HTTPException(status_code=500, detail=result.get("message", "生成宿舍餐失败"))
    return result


@app.get("/api/food-list")
def food_list() -> dict:
    """手动记录的食物候选列表。"""
    foods = []
    seen = set()
    for entry in MANUAL_FOOD_INDEX.values():
        name = entry["name"]
        if name in seen:
            continue
        seen.add(name)
        foods.append(
            {
                "name": name,
                "category": entry["category"],
                "portion_g": entry["portion_g"],
                "portion_label": entry["portion_label"],
                "kcal_per_100g": entry["per_100g"]["kcal"],
                "protein_per_100g": entry["per_100g"]["protein_g"],
            }
        )
    return {"status": "ok", "foods": foods}


@app.get("/api/food-lookup")
def food_lookup(
    q: str = "",
    quantity_g: float = 100,
    cooking_method: str = "original",
) -> dict:
    """按食物名和克数查询营养；本地库优先，其次 Open Food Facts。"""
    result = build_food_lookup(q, quantity_g, cooking_method)
    if result.get("status") != "ok":
        raise HTTPException(
            status_code=400,
            detail=result.get("message", "查询食物失败"),
        )
    return result


@app.post("/api/estimate-food")
def estimate_food(request: FoodEstimateRequest) -> dict:
    """用用户自己的 DeepSeek Key 估算未收录食物。

    只返回估算和置信区间，不写数据库；前端必须展示“AI 估算”并允许修改。
    """
    user_id = (request.user_id or "default").strip() or "default"
    food_name = (request.food_name or "").strip()
    if not food_name:
        raise HTTPException(status_code=400, detail="食物名称不能为空")
    if len(food_name) > 60:
        raise HTTPException(status_code=400, detail="食物名称最多 60 个字")
    portion_text = (request.portion_text or "").strip()[:60] or None
    quantity = request.quantity_g
    if quantity is not None:
        try:
            quantity = float(quantity)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="份量必须是数字")
        if not 1 <= quantity <= 3000:
            raise HTTPException(status_code=400, detail="份量需在 1-3000 克之间")

    api_key = request.api_key.get_secret_value().strip()
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="请先在右上角钥匙按钮填入你自己的 DeepSeek API Key。",
        )

    try:
        nutrition = estimate_food_with_ai(
            food_name, portion_text, api_key, quantity
        )
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"AI 估算失败：{exc}") from exc
    except Exception as exc:
        print(f"[API错误] AI 营养估算失败: {type(exc).__name__}: {exc}")
        raise deepseek_error_to_http(exc) from exc

    grams = float(nutrition.get("grams") or quantity or 100)
    factor = 100.0 / max(grams, 1.0)
    per_100g = {
        "kcal": round(nutrition["kcal"] * factor, 1),
        "protein_g": round(nutrition["protein_g"] * factor, 1),
        "carb_g": round(nutrition["carb_g"] * factor, 1),
        "fat_g": round(nutrition["fat_g"] * factor, 1),
    }
    return {
        "status": "ok",
        "user_id": user_id,
        "food_name": food_name,
        "quantity_g": round(grams, 1),
        "portion_text": portion_text,
        "per_100g": per_100g,
        "total": {
            "kcal": nutrition["kcal"],
            "protein_g": nutrition["protein_g"],
            "carb_g": nutrition["carb_g"],
            "fat_g": nutrition["fat_g"],
        },
        "confidence": nutrition.get("estimate_confidence", "medium"),
        "low_kcal": nutrition.get("estimate_low_kcal"),
        "high_kcal": nutrition.get("estimate_high_kcal"),
        "portion_assumed": nutrition.get("portion_assumed", False),
        "serving_description": nutrition.get("serving_description"),
        "note": nutrition.get("estimate_note"),
        "basis": nutrition.get("estimate_basis"),
        "source": "ai",
    }


def _parse_per_100g(raw: dict) -> tuple[dict | None, str | None]:
    if not isinstance(raw, dict):
        return None, "per_100g 必须是对象"
    limits = {
        "kcal": ("热量", 1200),
        "protein_g": ("蛋白质", 200),
        "carb_g": ("碳水", 200),
        "fat_g": ("脂肪", 200),
    }
    parsed = {}
    for key, (label, limit) in limits.items():
        try:
            value = float(raw.get(key))
        except (TypeError, ValueError):
            return None, f"{label}必须是数字"
        if not 0 <= value <= limit:
            return None, f"{label}需在 0-{limit} 之间"
        parsed[key] = round(value, 1)
    if parsed["kcal"] <= 0:
        return None, "热量必须大于 0"
    return parsed, None


@app.post("/api/manual-meal")
def manual_meal(request: ManualMealRequest) -> dict:
    """用户手动录入一餐：按每 100g 营养和克数换算后写入今日记录。"""
    user_id = (request.user_id or "default").strip() or "default"
    food_name = (request.food_name or "").strip()
    if not food_name:
        raise HTTPException(status_code=400, detail="食物名称不能为空")

    try:
        quantity = float(request.quantity_g)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="份量必须是数字")
    if not 1 <= quantity <= 3000:
        raise HTTPException(status_code=400, detail="份量需在 1-3000 克之间")

    amount_yuan = request.amount_yuan
    if amount_yuan is not None:
        try:
            amount_yuan = float(amount_yuan)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="金额必须是数字")
        if amount_yuan < 0:
            raise HTTPException(status_code=400, detail="金额不能为负数")

    meal_type = (request.meal_type or "").strip() or None

    per_100g = None
    entry = match_manual_food(food_name)
    source = (request.source or "").strip() or "manual"
    allowed_sources = {
        "manual", "custom", "ai", "vision", "local", "openfoodfacts"
    }
    if source not in allowed_sources:
        source = "manual"

    if request.per_100g is not None:
        per_100g, error = _parse_per_100g(request.per_100g)
        if error:
            raise HTTPException(status_code=400, detail=error)
        if source == "manual":
            source = "custom"
    else:
        lookup = build_food_lookup(food_name, quantity)
        if lookup.get("status") != "ok" or not lookup.get("found"):
            raise HTTPException(
                status_code=400,
                detail=lookup.get("message", "没有查到这种食物，请手动填写每 100g 数值"),
            )
        per_100g = lookup["food"]["per_100g"]
        source = lookup.get("source", "local")
        if entry is None and source == "local":
            entry = match_manual_food(lookup["food"]["name"])
        if entry is None:
            entry = {
                "name": lookup["food"]["name"],
                "category": lookup["food"].get("category", "自定义"),
                "flags": (),
            }
        food_name = lookup["food"]["name"]

    factor = quantity / 100.0
    total = {
        "kcal": int(round(float(per_100g["kcal"]) * factor)),
        "protein_g": round(float(per_100g["protein_g"]) * factor, 1),
        "carb_g": round(float(per_100g["carb_g"]) * factor, 1),
        "fat_g": round(float(per_100g["fat_g"]) * factor, 1),
    }
    feedback = build_food_feedback(
        per_100g,
        (entry or {}).get("flags", ()),
        (entry or {}).get("category", "自定义"),
    )
    protein_level, sodium_level, veg_level = _derive_meal_levels(total, entry)
    logged_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    estimate_confidence = (request.estimate_confidence or "").strip() or (
        "high" if request.per_100g is not None and source != "ai" else "medium"
    )
    if estimate_confidence not in {"low", "medium", "high"}:
        estimate_confidence = "medium"
    default_low, default_high = _estimate_range(
        total["kcal"], total["kcal"] * 0.85, total["kcal"] * 1.15
    )
    estimate_low = (
        int(request.estimate_low_kcal)
        if request.estimate_low_kcal is not None
        else default_low
    )
    estimate_high = (
        int(request.estimate_high_kcal)
        if request.estimate_high_kcal is not None
        else default_high
    )
    estimate_note = (request.estimate_note or "").strip()[:300] or (
        "按你填写的营养数据换算，不是秤量值。" if source == "custom"
        else "按常见食物库和份量估算，不是秤量值。"
    )

    try:
        with closing(connect_db()) as conn, conn:
            if request.photo_id is not None and not photo_owned_by(
                conn, request.photo_id, user_id
            ):
                raise HTTPException(status_code=400, detail="照片不存在")
            cursor = conn.execute(
                """
                INSERT INTO meal_logs
                    (user_id, food_name, amount_yuan, meal_type, kcal_estimate,
                     logged_at, protein_level, sodium_level, veg_level,
                     protein_g, carb_g, fat_g, photo_id, estimate_source,
                     estimate_confidence, estimate_low_kcal, estimate_high_kcal,
                     estimate_note, portion_text, quantity_g)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    food_name,
                    amount_yuan,
                    meal_type,
                    total["kcal"],
                    logged_at,
                    protein_level,
                    sodium_level,
                    veg_level,
                    total["protein_g"],
                    total["carb_g"],
                    total["fat_g"],
                    request.photo_id,
                    source,
                    estimate_confidence,
                    estimate_low,
                    estimate_high,
                    estimate_note,
                    (request.portion_text or "").strip()[:60] or None,
                    round(float(quantity), 1),
                ),
            )
            meal_id = cursor.lastrowid
            ensure_budget_row(conn, user_id)
            month_spent = sync_month_spent(conn, user_id)
    except sqlite3.Error as exc:
        print(f"  [数据库错误] {exc}")
        raise HTTPException(status_code=500, detail=f"写入数据库失败: {exc}")

    print(
        f"  [手动记录] user={user_id}，{food_name} {quantity:g}g，"
        f"{total['kcal']} kcal，蛋白 {total['protein_g']}g，"
        f"碳水 {total['carb_g']}g，脂肪 {total['fat_g']}g，来源={source}"
    )
    return {
        "status": "ok",
        "message": "已手动记录",
        "id": meal_id,
        "user_id": user_id,
        "food_name": food_name,
        "quantity_g": round(quantity, 1),
        "meal_type": meal_type,
        "amount_yuan": amount_yuan,
        "per_100g": per_100g,
        "total": total,
        "source": source,
        "estimate_confidence": estimate_confidence,
        "estimate_low_kcal": estimate_low,
        "estimate_high_kcal": estimate_high,
        "estimate_note": estimate_note,
        "portion_text": (request.portion_text or "").strip()[:60] or None,
        "pros": feedback["pros"],
        "cons": feedback["cons"],
        "photo_id": request.photo_id,
        "photo_url": photo_url_for(request.photo_id, user_id),
        "logged_at": logged_at,
        "month_spent_yuan": month_spent,
    }


@app.get("/api/trends")
def trends(user_id: str = "default", days: int = 7) -> dict:
    """近 N 天热量、三大营养素和花费趋势，默认 7 天。"""
    user_id = (user_id or "default").strip() or "default"
    data = build_trend_data(user_id, days)
    if data.get("status") != "ok":
        raise HTTPException(
            status_code=500,
            detail=data.get("message", "查询趋势数据失败"),
        )
    return data


@app.get("/api/offline-data")
def offline_data(user_id: str = "default") -> dict:
    """PWA 离线快照：只包含当前用户的汇总数据，不包含任何 API Key。"""
    user_id = (user_id or "default").strip() or "default"
    status_payload = status(user_id).model_dump()
    trend_payload = build_trend_data(user_id, 7)
    if trend_payload.get("status") != "ok":
        trend_payload = None
    return {
        "ok": True,
        "cache_version": 2,
        "user_id": user_id,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "today": status_payload,
        "trends": trend_payload,
        "note": "离线快照仅缓存当前用户的饮食汇总，不含 DeepSeek API Key。",
    }


@app.post("/api/scene", response_model=SceneResponse)
def scene_state(request: SceneRequest) -> SceneResponse:
    """接收场景指令，返回 3D 形象应切换到的动作状态。"""
    user_id = (request.user_id or "default").strip() or "default"
    explicit = (request.scene or "").strip().lower()
    message = (request.message or "").strip()

    if explicit and explicit not in VALID_SCENES:
        raise HTTPException(
            status_code=400,
            detail=f"无效场景：{explicit}；可选 {', '.join(sorted(VALID_SCENES))}",
        )

    if explicit:
        mode = explicit
        source = "explicit"
    else:
        detected = detect_scene(message)
        mode = detected or "idle"
        source = "message" if detected else "idle"

    return SceneResponse(
        user_id=user_id,
        scene=mode,
        action=SCENE_ACTIONS[mode],
        label=SCENE_LABELS.get(mode, "陪着你"),
        source=source,
        message=None,
    )


@app.get("/api/science-tip")
def science_tip(user_id: str = "default", offset: int = 0) -> dict:
    """每日科普：只返回指南/机构口径的短文，不调用大模型。"""
    return build_science_tip(user_id, offset)


@app.get("/api/scene-schedule")
def get_scene_schedule(user_id: str = "default") -> dict:
    """读取当前用户的场景时间表。"""
    user_id = (user_id or "default").strip() or "default"
    try:
        with closing(connect_db()) as conn:
            rows = conn.execute(
                """
                SELECT scene, start_min, end_min, enabled
                FROM scene_schedules
                WHERE user_id = ?
                ORDER BY start_min
                """,
                (user_id,),
            ).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"读取场景时间表失败: {exc}")

    return {
        "status": "ok",
        "user_id": user_id,
        "schedules": [
            {
                "scene": row["scene"],
                "start_min": int(row["start_min"]),
                "end_min": int(row["end_min"]),
                "enabled": bool(row["enabled"]),
            }
            for row in rows
        ],
        "labels": SCENE_LABELS,
    }


@app.post("/api/scene-schedule")
def save_scene_schedule(request: SceneScheduleRequest) -> dict:
    """保存一个场景的时间段（同一场景覆盖旧设置）。"""
    user_id = (request.user_id or "default").strip() or "default"
    scene = (request.scene or "").strip().lower()
    if scene not in SCENE_LABELS:
        raise HTTPException(
            status_code=400,
            detail=f"无效场景：{scene}；可选 {', '.join(SCENE_LABELS)}",
        )

    start_min = int(request.start_min)
    end_min = int(request.end_min)
    if not (0 <= start_min <= 1439 and 0 <= end_min <= 1439) or start_min == end_min:
        raise HTTPException(
            status_code=400,
            detail=(
                "时间需在 00:00-23:59 内，且开始和结束不能相同"
                "（结束早于开始表示跨午夜）"
            ),
        )

    try:
        with closing(connect_db()) as conn, conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO scene_schedules
                    (user_id, scene, start_min, end_min, enabled, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    scene,
                    start_min,
                    end_min,
                    1 if request.enabled else 0,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
    except sqlite3.Error as exc:
        raise HTTPException(status_code=500, detail=f"保存场景时间表失败: {exc}")

    return {
        "status": "ok",
        "user_id": user_id,
        "scene": scene,
        "start_min": start_min,
        "end_min": end_min,
        "enabled": bool(request.enabled),
    }


@app.post("/api/transcribe")
def transcribe(request: TranscribeRequest) -> dict:
    """本地 Vosk 语音转写：接收浏览器录制的 WAV data URL。"""
    user_id = (request.user_id or "default").strip() or "default"
    data_url = (request.audio or "").strip()
    match = re.match(r"^data:audio/(?:wav|x-wav);base64,([A-Za-z0-9+/=\s]+)$", data_url)
    if not match:
        raise HTTPException(status_code=400, detail="录音需为 WAV data URL")
    try:
        raw = base64.b64decode(re.sub(r"\s+", "", match.group(1)), validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="录音数据无法解析")
    started = time.time()
    try:
        result = transcribe_wav_bytes(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        print(f"[语音] 转写失败: {type(exc).__name__}: {exc}")
        raise HTTPException(status_code=500, detail="本地语音识别失败，请改用文字输入") from exc
    return {
        "status": "ok" if result["text"] else "no_speech",
        "user_id": user_id,
        "text": result["text"],
        "duration_sec": result["duration_sec"],
        "elapsed_ms": int((time.time() - started) * 1000),
        "engine": "vosk-local",
    }


@app.post("/api/chat", response_model=ChatResponse)
def chat(request: ChatRequest) -> ChatResponse:
    message = request.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="消息不能为空")

    # 网页端强制使用用户自己的 Key，不回退到服务端环境变量。
    api_key = (
        request.api_key.get_secret_value().strip()
        if request.api_key is not None
        else ""
    )
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="请先在右上角钥匙按钮填入你自己的 DeepSeek API Key。",
        )

    scene = detect_scene(message)
    try:
        reply = chat_with_agent(
            message,
            request.user_id,
            api_key=api_key,
            scene=scene,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        print(f"[API错误] {type(exc).__name__}: {exc}")
        raise deepseek_error_to_http(exc) from exc

    return ChatResponse(reply=reply, scene=scene)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/manifest.webmanifest", include_in_schema=False)
def web_manifest() -> FileResponse:
    """PWA 清单：桌面图标、启动页和独立窗口配置。"""
    return FileResponse(
        STATIC_DIR / "manifest.webmanifest",
        media_type="application/manifest+json",
    )


@app.get("/sw.js", include_in_schema=False)
def service_worker() -> FileResponse:
    """Service Worker 必须从站点根路径提供，才能拦截全站请求。"""
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache",
        },
    )


@app.get("/apple-touch-icon.png", include_in_schema=False)
def apple_touch_icon() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "icons" / "apple-touch-icon.png",
        media_type="image/png",
    )


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "icons" / "favicon.png",
        media_type="image/png",
    )


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
