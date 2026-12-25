# NEXTRONIC CareBand — مشروع ثالث مستقل

**النسخة:** Prototype v0.1.0  
**المنصة المستهدفة:** Raspberry Pi OS 64-bit على Raspberry Pi (اختبرنا بناء الملفات برمجيًا فقط، وليس على بوردك الفعلي).

## 1) فكرة المشروع

مشروع wearable مستقل يجمع:
- Raspberry Pi + كاميرا متوافقة مع `rpicam-still`.
- شاشة I²C Character LCD (الإعداد الافتراضي 16x2 عبر PCF8574).
- MPU6050 لقراءات الحركة والتسارع والجيروسكوب.
- MAX30102 لقراءة الإشارة الضوئية RED/IR مع **تقدير نبض تجريبي فقط** عند جودة إشارة مناسبة.
- NFC عبر PN532 على I²C (قارئ UID فقط في النسخة الحالية).
- Gemini Live للصوت المباشر لشرح الجهاز والبيانات الهندسية فقط.
- CodeCraft Vision لتحليل صور الإلكترونيات/الجهاز فقط. الالتقاط في هذه النسخة صورة ثابتة عند تشغيل الأمر، وليس بث فيديو مستمر.
- SQLite محلية، تشفير للحقول المحفوظة، تسجيل JSON/Excel، وملفات توسعة لموقع ويب لاحقًا.

هذه النسخة **مسجل بيانات إلكتروني/نموذج تعليمي وتجريبي** وليست جهازًا طبيًا معتمدًا، ولا تشخّص حالة أو تنبّه عن الطوارئ. لا تحسب SpO₂، ولا تعتبر تقدير النبض قراءة طبية.

## 2) حدود النسخة

- لا تحتوي على تعريف أدوية أو أقراص أو كبسولات من الصور.
- لا تحدد جرعات أو مواعيد علاج أو أعراضًا جانبية، ولا تعمل كطبيب أو صيدلي.
- لا تستنتج حالة صحية من MPU أو MAX30102، ولا ترسل تنبيهات طبية تلقائية.
- CodeCraft Vision هنا مخصص لوصف الإلكترونيات ومكونات الجهاز فقط. لو ظهرت أدوية/وصفات في الصورة، يجب أن يرفض التعرف عليها.
- Telegram اختياري لحالة الجهاز التقنية فقط، مثل عدم اكتشاف حساس؛ ليس لإطلاق إنذارات طبية.
- لا يوجد موقع ويب أو مزامنة مع هاتف أو رفع سجلات إلى خادم في هذه النسخة. يوجد تصميم API مقترح فقط داخل `docs/WEB_SYNC_DESIGN_AR.md`.
- تحليل CodeCraft يرفع الصورة الثابتة إلى مزود خارجي؛ لا تلتقط صورًا خاصة أو أشخاصًا أو مستندات.

## 3) المجلدات

```text
NEXTRONIC_CareBand/
├── main.py
├── install.sh
├── requirements-pi.txt
├── .env.example
├── app/
│   ├── ai/                 # Gemini Live + CodeCraft Vision
│   ├── camera/             # التقاط الصور
│   ├── display/            # LCD I2C
│   ├── nfc/                # PN532 I2C
│   ├── notifications/      # Telegram لحالة الجهاز فقط
│   ├── reports/            # Excel يومي
│   ├── sensors/            # MPU6050 + MAX30102 + monitor
│   ├── config.py
│   ├── security.py         # Fernet encryption key
│   └── storage.py          # SQLite
├── tools/                  # فحوصات النسخ الاحتياطي والبيئة
├── tests/                  # اختبارات برمجية محلية
├── hardware/               # دليل التوصيل والفولتية
├── docs/                   # الخصوصية وربط الموقع لاحقًا
├── data/                   # قاعدة البيانات المحلية المشفرة
├── captures/               # الصور التي يلتقطها المستخدم
├── exports/                # تقارير Excel (غير مشفرة)
├── logs/                   # سجلات التشغيل
├── backups/                # النسخ الاحتياطية
└── .secrets/               # مفتاح التشفير المحلي
```

## 4) التثبيت على Raspberry Pi الجديد

انسخ المجلد إلى الراسبيري، ثم افتح Terminal:

```bash
cd ~/NEXTRONIC_CareBand
chmod +x install.sh
./install.sh
```

السكريبت ينزل حزم النظام، ينشئ `.venv` مستقلة، ويثبت المكتبات من `requirements-pi.txt`، ثم ينشئ `.env` من المثال ويجهز قاعدة البيانات. شغّله كمستخدم عادي، وليس بـ`sudo`.

فعّل I²C من:

```bash
sudo raspi-config
```

ثم من **Interface Options → I2C → Enable**، وأعد التشغيل عند الحاجة.

## 5) إعداد مفاتيح الـAPI

```bash
cd ~/NEXTRONIC_CareBand
nano .env
```

أدخل `GEMINI_API_KEY` و`CODECRAFT_API_KEY` محليًا فقط. لا ترسل الملف في واتساب أو ترفعه على GitHub.

القيم الافتراضية متوافقة مع المشروع الأصلي:
- Gemini Live model: `gemini-3.8-live`.
- Gemini audio: input PCM 16 kHz / output PCM 24 kHz، وVoice `Puck`.
- CodeCraft base URL: `https://codecraftapi.com/v1`.
- CodeCraft model: `gpt-5.6-luna`.

تحقق من وجود النموذج وصلاحية Vision في حساب CodeCraft:

```bash
.venv/bin/python main.py --list-vision-models
```

ولو حسابك يعرض Model ID مختلفًا، انسخه كما هو إلى `CODECRAFT_VISION_MODEL` في `.env`.

## 6) اختبارات القطع — كل قطعة منفصلة

نفّذ الاختبارات بعد التأكد من التوصيلات والفولتية:

```bash
.venv/bin/python main.py --test storage
.venv/bin/python main.py --test mpu
.venv/bin/python main.py --test max
.venv/bin/python main.py --test lcd
.venv/bin/python main.py --test camera
.venv/bin/python main.py --test nfc
.venv/bin/python main.py --test audio
```

أو مجموعة الاختبارات كلها:

```bash
.venv/bin/python main.py --test all
```

اختبار NFC ينتظر 15 ثانية فقط. الاختبارات التي تعتمد على قطعة غير موصلة ستظهر كفشل/عدم اكتشاف، وهذا لا يعني أن البرنامج نفسه تالف.

## 7) تشغيل المشروع

تشغيل تسجيل الحساسات وعرض حالة الجهاز على LCD:

```bash
.venv/bin/python main.py --run
```

التشغيل مع Gemini Live:

```bash
.venv/bin/python main.py --run --voice
```

التقاط صورة عامة للإلكترونيات فقط وتحليل المكونات الظاهرة عبر CodeCraft (لا تصوّر أشخاصًا أو أدوية أو مستندات أو بيانات شخصية):

```bash
.venv/bin/python main.py --capture-image
```

تصدير سجل يوم محدد إلى Excel:

```bash
.venv/bin/python main.py --export-day 2026-11-24
```

يوجد أيضًا ملف قالب فارغ `CareBand_Log_Template.xlsx` لتسجيل البيانات يدويًا أو مراجعة الأعمدة. التصدير اليومي يُنشئ 3 صفحات: `Daily Summary`, `Sensor Readings`, `Device Events`. ملف Excel غير مشفر؛ احفظه في مكان خاص.

## 8) تخزين البيانات والـSD

لعرض بطاقة SD والأقراص ونقاط التركيب والمساحة المتبقية:

```bash
bash tools/sd_storage_report.sh
```



- قاعدة البيانات: `data/careband.sqlite3`.
- الصور: `captures/`.
- Excel: `exports/`.
- ملفات التشغيل: `logs/`.
- النسخ الاحتياطية: `backups/`.
- مفتاح التشفير: `.secrets/data.key`.

يتم تشفير Payloads الحساسة داخل SQLite باستخدام مفتاح Fernet محلي. المفتاح موجود على نفس الجهاز في هذه النسخة، لذلك هذا **ليس بديلًا عن تشفير قرص SD بالكامل**. احفظ نسخة المفتاح ونسخة قاعدة البيانات في مكانين آمنين منفصلين، ولا ترفع `.secrets` إلى مستودع عام.

## 9) NFC

الكود الحالي يدعم PN532 عبر I²C ويقرأ UID فقط ثم يخزن HMAC pseudonym بدل UID الخام. تأكد أن الشاشة Character LCD متوافقة مع HD44780/PCF8574؛ العرض الحالي 16x2 ASCII/Latin فقط، ولا يعرض العربية بشكل صحيح. لا يكتب بيانات المريض على البطاقة ولا يرفع السجل إلى موقع. في مرحلة الموقع، يُفضّل أن تحتوي البطاقة على random opaque token أو رابط آمن فقط، وتبقى البيانات على خادم محمي يتطلب تسجيل دخول وموافقة.

> إذا كانت وحدتك RC522 وليست PN532، فلا تستخدم توصيل PN532 لها؛ يلزم Driver وطريقة توصيل SPI مختلفة.

## 10) استكشاف الأعطال

```bash
sudo i2cdetect -y 1
arecord -l
aplay -l
rpicam-still --list-cameras
lsblk -f
df -h
```

عناوين I²C الافتراضية في `.env.example`: MPU `0x68`, MAX30102 `0x57`, LCD `0x27`. دي افتراضات شائعة وليست تأكيدًا لموديل البورد عندك. غيّرها بعد القياس الفعلي.

## 11) مهم قبل الاستخدام مع أي شخص

لا تستخدم النموذج لمراقبة مريض على أنه وسيلة أمان أو علاج. قراءات MAX30102 وقياسات الحركة تتأثر بموضع التثبيت، جودة التوصيل، الحركة، الإضاءة والطاقة. لا توقف متابعة طبية أو تعليمات مختص اعتمادًا على هذا المشروع.
