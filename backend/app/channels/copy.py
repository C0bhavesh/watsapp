from typing import Final

SUPPORTED_LANGUAGES: Final = ("en", "hi", "hinglish", "gu")
DEFAULT_LANGUAGE: Final = "en"
# Meta rejects an empty template body parameter (named or positional) — every template-sending
# call site substitutes this when a real value is unavailable, rather than sending "".
EMPTY_PARAM_PLACEHOLDER: Final = "-"

_COPY: Final[dict[str, dict[str, str]]] = {
    # {order_name} is interpolated via str.format() at the call site (order_actions.py).
    "order_confirmed": {
        "en": "Your order {order_name} has been confirmed. Thank you for shopping with us!",
        "hi": "आपका ऑर्डर {order_name} कन्फर्म हो गया है। हमारे साथ शॉपिंग करने के लिए धन्यवाद!",
        "hinglish": (
            "Aapka order {order_name} confirm ho gaya hai. "
            "Humare saath shopping karne ke liye dhanyawad!"
        ),
        "gu": "તમારો ઓર્ડર {order_name} કન્ફર્મ થઈ ગયો છે. અમારી સાથે શોપિંગ કરવા બદલ આભાર!",
    },
    "cancel_confirm_prompt": {
        "en": "Are you sure you want to cancel this order? This cannot be undone.",
        "hi": "क्या आप वाकई यह ऑर्डर कैंसल करना चाहते हैं? इसे बाद में वापस नहीं किया जा सकता।",
        "hinglish": (
            "Kya aap sach mein yeh order cancel karna chahte hain? Yeh baad mein wapas nahi hoga."
        ),
        "gu": "શું તમે ખરેખર આ ઓર્ડર કેન્સલ કરવા માંગો છો? આ પછીથી પાછું નહીં થાય.",
    },
    "order_cancelled": {
        "en": "Your order has been cancelled as requested.",
        "hi": "आपके अनुरोध पर आपका ऑर्डर कैंसल कर दिया गया है।",
        "hinglish": "Aapke request par order cancel kar diya gaya hai.",
        "gu": "તમારી વિનંતી મુજબ તમારો ઓર્ડર કેન્સલ કરવામાં આવ્યો છે.",
    },
    "error_fallback": {
        "en": "Something went wrong on our end. Please try again shortly.",
        "hi": "हमारी ओर से कुछ गड़बड़ी हुई है। कृपया थोड़ी देर बाद पुनः प्रयास करें।",
        "hinglish": "Kuch gadbad ho gayi hai hamari taraf se. Thodi der baad try karein.",
        "gu": "અમારી તરફથી કંઈક ગડબડ થઈ છે. કૃપા કરીને થોડી વાર પછી ફરી પ્રયાસ કરો.",
    },
    "case_opened": {
        "en": (
            "We are sorry for the trouble. Your concern has been passed to our support team, "
            "and you will get a reply here in this chat within 48 hours. "
            "Thank you for your patience."
        ),
        "hi": (
            "असुविधा के लिए हमें खेद है। आपकी समस्या हमारी सपोर्ट टीम को भेज दी गई है, "
            "और आपको इसी चैट में 48 घंटे के भीतर जवाब मिल जाएगा। आपके धैर्य के लिए धन्यवाद।"
        ),
        "hinglish": (
            "Hume is takleef ke liye khed hai. Aapki problem hamari support team ko bhej di "
            "gayi hai, aur aapko isi chat mein 48 ghante ke andar reply mil jayega. "
            "Aapke sabr ke liye dhanyawad."
        ),
        "gu": (
            "અસુવિધા માટે અમે દિલગીર છીએ. તમારી સમસ્યા અમારી સપોર્ટ ટીમને મોકલી દેવામાં આવી છે, "
            "અને તમને આ જ ચેટમાં 48 કલાકની અંદર જવાબ મળશે. તમારી ધીરજ બદલ આભાર."
        ),
    },
    "case_still_open": {
        "en": (
            "Your concern is still with our support team. We have not forgotten you and "
            "will reply here as soon as we can."
        ),
        "hi": (
            "आपकी समस्या अभी भी हमारी सपोर्ट टीम के पास है। हम आपको भूले नहीं हैं और जल्द से जल्द यहीं जवाब देंगे।"
        ),
        "hinglish": (
            "Aapki problem abhi bhi hamari support team ke paas hai. Hum aapko bhule nahi hain "
            "aur jaldi se jaldi yahin reply karenge."
        ),
        "gu": (
            "તમારી સમસ્યા હજી પણ અમારી સપોર્ટ ટીમ પાસે છે. અમે તમને ભૂલ્યા નથી અને "
            "બને તેટલી જલ્દી અહીં જ જવાબ આપીશું."
        ),
    },
    # --- Complaint intake (2026-12-09): fixed questions, never LLM-written. Each question keeps
    # its "?" near the end so a bare "ok" reply still reaches the intake (ack_detector tail rule).
    # {orders} is interpolated via str.format() in core/intake_flow.intake_reply.
    "intake_sorry": {
        "en": "We are sorry to hear about this.",
        "hi": "यह जानकर हमें खेद है।",
        "hinglish": "Yeh jaankar hume khed hai.",
        "gu": "આ જાણીને અમને દુઃખ થયું.",
    },
    "intake_ask_order": {
        "en": "Your recent orders are {orders}. Which order is this about?",
        "hi": "आपके हाल के ऑर्डर ये हैं: {orders}। यह किस ऑर्डर के बारे में है?",
        "hinglish": "Aapke recent orders yeh hain: {orders}. Yeh kis order ke baare mein hai?",
        "gu": "તમારા તાજેતરના ઓર્ડર આ છે: {orders}. આ કયા ઓર્ડર વિશે છે?",
    },
    "intake_ask_product": {
        "en": "Which product has the problem? You can tell us its name or colour.",
        "hi": "किस प्रोडक्ट में समस्या है? आप उसका नाम या रंग बता सकते हैं।",
        "hinglish": "Kis product mein problem hai? Aap uska naam ya colour bata sakte hain.",
        "gu": "કઈ પ્રોડક્ટમાં સમસ્યા છે? તમે તેનું નામ અથવા રંગ જણાવી શકો છો.",
    },
    "intake_ask_photo": {
        "en": "Could you please send a clear photo of the product showing the problem?",
        "hi": "क्या आप कृपया प्रोडक्ट की एक साफ़ फ़ोटो भेज सकते हैं जिसमें समस्या दिखे?",
        "hinglish": "Kya aap please product ki ek clear photo bhej sakte hain jisme problem dikhe?",
        "gu": "શું તમે કૃપા કરીને પ્રોડક્ટનો એક સ્પષ્ટ ફોટો મોકલી શકો જેમાં સમસ્યા દેખાય?",
    },
    "intake_ask_video": {
        "en": "If you recorded an unboxing video, could you please send it here?",
        "hi": "अगर आपने अनबॉक्सिंग वीडियो बनाया था, तो क्या आप उसे यहां भेज सकते हैं?",
        "hinglish": "Agar aapne unboxing video banaya tha, to kya aap use yahan bhej sakte hain?",
        "gu": "જો તમે અનબોક્સિંગ વીડિયો બનાવ્યો હોય, તો શું તમે તે અહીં મોકલી શકો?",
    },
    "intake_thanks": {
        "en": "Thank you, we have noted that.",
        "hi": "धन्यवाद, हमने यह नोट कर लिया है।",
        "hinglish": "Dhanyawad, humne yeh note kar liya hai.",
        "gu": "આભાર, અમે આ નોંધી લીધું છે.",
    },
    # Lone negative emoji (2026-12-09): one short question, no LLM call, no case, no alert.
    "emoji_sorry": {
        "en": "Sorry to hear that. What went wrong?",
        "hi": "यह सुनकर दुख हुआ। क्या गड़बड़ हुई?",
        "hinglish": "Yeh sunkar bura laga. Kya problem hui?",
        "gu": "આ સાંભળીને દુઃખ થયું. શું તકલીફ થઈ?",
    },
    # --- Phase 5: deterministic confirm/cancel button-tap replies ---
    "confirm_success": {
        "en": "Thank you, your order is confirmed. We will ship it soon.",
        "hi": "धन्यवाद, आपका ऑर्डर कन्फर्म हो गया है। हम इसे जल्द भेजेंगे।",
        "hinglish": "Thank you, aapka order confirm ho gaya hai. Hum ise jaldi ship karenge.",
        "gu": "આભાર, તમારો ઓર્ડર કન્ફર્મ થઈ ગયો છે. અમે તેને જલ્દી મોકલીશું.",
    },
    "already_confirmed": {
        "en": "This order is already confirmed. There is nothing more to do.",
        "hi": "यह ऑर्डर पहले ही कन्फर्म हो चुका है। अब कुछ और करने की ज़रूरत नहीं है।",
        "hinglish": "Yeh order pehle se confirm hai. Kuch aur karne ki zaroorat nahi hai.",
        "gu": "આ ઓર્ડર પહેલેથી જ કન્ફર્મ છે. હવે બીજું કંઈ કરવાની જરૂર નથી.",
    },
    "cancel_are_you_sure": {
        "en": "Are you sure you want to cancel this order? This cannot be undone.",
        "hi": "क्या आप वाकई यह ऑर्डर कैंसल करना चाहते हैं? इसे बाद में वापस नहीं किया जा सकता।",
        "hinglish": (
            "Kya aap sach mein yeh order cancel karna chahte hain? Yeh baad mein wapas nahi hoga."
        ),
        "gu": "શું તમે ખરેખર આ ઓર્ડર કેન્સલ કરવા માંગો છો? આ પછીથી પાછું નહીં થાય.",
    },
    "cancel_yes_title": {
        "en": "Yes, cancel",
        "hi": "हां, कैंसल करें",
        "hinglish": "Haan, cancel",
        "gu": "હા, કેન્સલ કરો",
    },
    "cancel_no_title": {
        "en": "No, keep it",
        "hi": "नहीं, रखें",
        "hinglish": "Nahi, rakhein",
        "gu": "ના, રહેવા દો",
    },
    # Typed-"cancel" variants (core.cancel_offer) that NAME the order, since the customer did not
    # tap a button on a specific order message. {order_name} is interpolated via str.format() in
    # order_actions.ask_cancel_confirmation. The button-tap path keeps the unnamed keys above/below.
    "cancel_are_you_sure_named": {
        "en": "Do you want to cancel order {order_name}? This cannot be undone.",
        "hi": "क्या आप ऑर्डर {order_name} कैंसल करना चाहते हैं? इसे बाद में वापस नहीं किया जा सकता।",
        "hinglish": (
            "Kya aap order {order_name} cancel karna chahte hain? Yeh baad mein wapas nahi hoga."
        ),
        "gu": "શું તમે ઓર્ડર {order_name} કેન્સલ કરવા માંગો છો? આ પછીથી પાછું નહીં થાય.",
    },
    "already_cancelled_named": {
        "en": "Order {order_name} is already cancelled. There is nothing more to do.",
        "hi": "ऑर्डर {order_name} पहले ही कैंसल हो चुका है। अब कुछ और करने की ज़रूरत नहीं है।",
        "hinglish": (
            "Order {order_name} pehle se cancel ho chuka hai. Kuch aur karne ki zaroorat nahi hai."
        ),
        "gu": "ઓર્ડર {order_name} પહેલેથી જ કેન્સલ થઈ ગયો છે. હવે બીજું કંઈ કરવાની જરૂર નથી.",
    },
    "cancel_not_available_prepaid_named": {
        "en": (
            "Order {order_name} was prepaid, so it can't be cancelled once placed. "
            "Please contact our support team for help."
        ),
        "hi": (
            "ऑर्डर {order_name} प्रीपेड था, इसलिए इसे ऑर्डर देने के बाद कैंसल नहीं किया जा सकता। "
            "कृपया सहायता के लिए हमारी टीम से संपर्क करें।"
        ),
        "hinglish": (
            "Order {order_name} prepaid tha, isliye order place hone ke baad ise cancel nahi kar "
            "sakte. Please help ke liye hamari team se baat karein."
        ),
        "gu": (
            "ઓર્ડર {order_name} પ્રીપેડ હતો, તેથી ઓર્ડર આપ્યા પછી તેને કેન્સલ કરી શકાતો નથી. "
            "કૃપા કરીને મદદ માટે અમારી ટીમનો સંપર્ક કરો."
        ),
    },
    "cancel_too_late_named": {
        "en": (
            "Order {order_name} has already been dispatched, so it cannot be cancelled here. "
            "Please contact our support team for help."
        ),
        "hi": (
            "ऑर्डर {order_name} पहले ही भेजा जा चुका है, इसलिए इसे यहां कैंसल नहीं किया जा सकता। "
            "कृपया सहायता के लिए हमारी टीम से संपर्क करें।"
        ),
        "hinglish": (
            "Order {order_name} pehle se dispatch ho chuka hai, isliye ise yahan cancel nahi kar "
            "sakte. Please help ke liye hamari team se baat karein."
        ),
        "gu": (
            "ઓર્ડર {order_name} પહેલેથી જ મોકલાઈ ગયો છે, તેથી તેને અહીં કેન્સલ કરી શકાતો નથી. "
            "કૃપા કરીને મદદ માટે અમારી ટીમનો સંપર્ક કરો."
        ),
    },
    # Ack for a bare "hindi"/"english" (spec 2026-12-15 section 7); hinglish/gu fall back to en.
    "language_switched": {
        "en": "Sure! We'll send you all messages in English from now on. 😊",
        "hi": "ठीक है! अब से हम आपको सभी संदेश हिंदी में भेजेंगे। 😊",
    },
    # Body of the typed-"cancel" order picker (core.cancel_offer): one button per eligible order.
    "cancel_pick_order": {
        "en": "Which order would you like to cancel? Please pick one below.",
        "hi": "आप कौन सा ऑर्डर कैंसल करना चाहते हैं? कृपया नीचे से एक चुनें।",
        "hinglish": "Aap kaunsa order cancel karna chahte hain? Neeche se ek chunein.",
        "gu": "તમે કયો ઓર્ડર કેન્સલ કરવા માંગો છો? કૃપા કરીને નીચેથી એક પસંદ કરો.",
    },
    # {order_name} is interpolated via str.format() at the call site (order_actions.py).
    "cancel_requested": {
        "en": "Your order {order_name} has been cancelled.",
        "hi": "आपका ऑर्डर {order_name} कैंसल कर दिया गया है।",
        "hinglish": "Aapka order {order_name} cancel kar diya gaya hai.",
        "gu": "તમારો ઓર્ડર {order_name} કેન્સલ કરવામાં આવ્યો છે.",
    },
    "cancel_kept": {
        "en": "No problem, we have kept your order as it is.",
        "hi": "कोई बात नहीं, हमने आपका ऑर्डर वैसे ही रखा है।",
        "hinglish": "Koi baat nahi, humne aapka order waise hi rakha hai.",
        "gu": "કોઈ વાંધો નહીં, અમે તમારો ઓર્ડર એમ જ રાખ્યો છે.",
    },
    "cancel_too_late": {
        "en": (
            "This order has already been dispatched, so it cannot be cancelled here. "
            "Please contact our support team for help."
        ),
        "hi": (
            "यह ऑर्डर पहले ही भेजा जा चुका है, इसलिए इसे यहां कैंसल नहीं किया जा सकता। "
            "कृपया सहायता के लिए हमारी टीम से संपर्क करें।"
        ),
        "hinglish": (
            "Yeh order pehle se dispatch ho chuka hai, isliye ise yahan cancel nahi kar sakte. "
            "Please help ke liye hamari team se baat karein."
        ),
        "gu": (
            "આ ઓર્ડર પહેલેથી જ મોકલાઈ ગયો છે, તેથી તેને અહીં કેન્સલ કરી શકાતો નથી. "
            "કૃપા કરીને મદદ માટે અમારી ટીમનો સંપર્ક કરો."
        ),
    },
    "already_cancelled": {
        "en": "This order is already cancelled. There is nothing more to do.",
        "hi": "यह ऑर्डर पहले ही कैंसल हो चुका है। अब कुछ और करने की ज़रूरत नहीं है।",
        "hinglish": "Yeh order pehle se cancel ho chuka hai. Kuch aur karne ki zaroorat nahi hai.",
        "gu": "આ ઓર્ડર પહેલેથી જ કેન્સલ થઈ ગયો છે. હવે બીજું કંઈ કરવાની જરૂર નથી.",
    },
    "cancel_not_available_prepaid": {
        "en": (
            "This order was prepaid, so it can't be cancelled once placed. "
            "Please contact our support team for help."
        ),
        "hi": (
            "यह ऑर्डर प्रीपेड था, इसलिए इसे ऑर्डर देने के बाद कैंसल नहीं किया जा सकता। "
            "कृपया सहायता के लिए हमारी टीम से संपर्क करें।"
        ),
        "hinglish": (
            "Yeh order prepaid tha, isliye order place hone ke baad ise cancel nahi kar sakte. "
            "Please help ke liye hamari team se baat karein."
        ),
        "gu": (
            "આ ઓર્ડર પ્રીપેડ હતો, તેથી ઓર્ડર આપ્યા પછી તેને કેન્સલ કરી શકાતો નથી. "
            "કૃપા કરીને મદદ માટે અમારી ટીમનો સંપર્ક કરો."
        ),
    },
    # Typed-cancel on a PREPAID order (B2): the bot never cancels a prepaid order itself, so the
    # request is handed to a human who cancels it manually. This is the customer-facing ack sent
    # alongside the hand-over.
    "cancel_prepaid_handoff": {
        "en": "Our team will cancel your order for you.",
        "hi": "हमारी टीम आपका ऑर्डर आपके लिए कैंसल कर देगी।",
        "hinglish": "Hamari team aapka order aapke liye cancel kar degi.",
        "gu": "અમારી ટીમ તમારો ઓર્ડર તમારા માટે કેન્સલ કરી આપશે.",
    },
    # Typed-cancel on an already-DISPATCHED prepaid order where the customer INSISTS after the first
    # refusal (owner decision 2026-12-22): the case is handed to a human and the customer is told
    # they will get a reply within 48 hours. {order_name} is interpolated at the call site.
    "cancel_dispatched_handoff": {
        "en": (
            "Order {order_name} has already been dispatched, so we cannot cancel it here. "
            "We have shared your request with our team and they will reply here within 48 hours."
        ),
        "hi": (
            "ऑर्डर {order_name} पहले ही भेजा जा चुका है, इसलिए इसे यहां कैंसल नहीं किया जा सकता। "
            "हमने आपका अनुरोध हमारी टीम को दे दिया है और वह 48 घंटे के भीतर यहीं जवाब देगी।"
        ),
        "hinglish": (
            "Order {order_name} pehle se dispatch ho chuka hai, isliye ise yahan cancel nahi kar "
            "sakte. Humne aapka request hamari team ko de diya hai aur woh 48 ghante ke andar "
            "yahin reply karegi."
        ),
        "gu": (
            "ઓર્ડર {order_name} પહેલેથી જ મોકલાઈ ગયો છે, તેથી તેને અહીં કેન્સલ કરી શકાતો નથી. "
            "અમે તમારી વિનંતી અમારી ટીમને આપી દીધી છે અને તે 48 કલાકની અંદર અહીં જ જવાબ આપશે."
        ),
    },
    "cancel_failed": {
        "en": (
            "We could not cancel your order just now. "
            "Our team will look into it and get back to you."
        ),
        "hi": ("हम अभी आपका ऑर्डर कैंसल नहीं कर सके। हमारी टीम इसे देखकर आपसे संपर्क करेगी।"),
        "hinglish": (
            "Hum abhi aapka order cancel nahi kar paaye. Hamari team ise dekhkar aapse baat karegi."
        ),
        "gu": ("અમે અત્યારે તમારો ઓર્ડર કેન્સલ કરી શક્યા નથી. અમારી ટીમ તેને જોઈને તમારો સંપર્ક કરશે."),
    },
    "not_found": {
        "en": (
            "We could not access that order for this number. If you need help, "
            "please share your order number and we will check."
        ),
        "hi": (
            "हम इस नंबर के लिए वह ऑर्डर नहीं देख सके। यदि आपको मदद चाहिए, "
            "तो कृपया अपना ऑर्डर नंबर बताएं, हम जांच करेंगे।"
        ),
        "hinglish": (
            "Hum is number ke liye woh order access nahi kar paaye. Agar madad chahiye, "
            "to apna order number bataiye, hum check karenge."
        ),
        "gu": (
            "અમે આ નંબર માટે તે ઓર્ડર જોઈ શક્યા નથી. જો તમને મદદ જોઈએ, "
            "તો કૃપા કરીને તમારો ઓર્ડર નંબર જણાવો, અમે તપાસ કરીશું."
        ),
    },
    # --- Greeting menu (chat quality improvements, 2026-12-09): fixed copy, no LLM. Meta list
    # limits: button <= 20 chars, section and row titles <= 24 (tests/test_copy.py).
    "menu_body": {
        "en": (
            "Hello! Welcome to Thetavas. How can we help you today? "
            "Tap the button below to choose an option."
        ),
        "hi": (
            "नमस्ते! Thetavas में आपका स्वागत है। आज हम आपकी क्या मदद करें? "
            "विकल्प चुनने के लिए नीचे दिया बटन दबाएँ।"
        ),
        "hinglish": (
            "Namaste! Thetavas mein aapka swagat hai. Aaj hum aapki kya madad karein? "
            "Option chunne ke liye neeche button dabayein."
        ),
        "gu": (
            "નમસ્તે! Thetavas માં તમારું સ્વાગત છે. આજે અમે તમારી શું મદદ કરીએ? વિકલ્પ પસંદ કરવા નીચેનું બટન દબાવો."
        ),
    },
    "menu_button": {
        "en": "Choose an option",
        "hi": "विकल्प चुनें",
        "hinglish": "Option chunein",
        "gu": "વિકલ્પ પસંદ કરો",
    },
    "menu_section": {
        "en": "How can we help?",
        "hi": "हम कैसे मदद करें?",
        "hinglish": "Kaise madad karein?",
        "gu": "અમે કેવી રીતે મદદ કરીએ?",
    },
    "menu_row_track": {
        "en": "Track my order",
        "hi": "मेरा ऑर्डर ट्रैक करें",
        "hinglish": "Order track karein",
        "gu": "મારો ઓર્ડર ટ્રેક કરો",
    },
    "menu_row_return": {
        "en": "Return or exchange",
        "hi": "रिटर्न या एक्सचेंज",
        "hinglish": "Return ya exchange",
        "gu": "રિટર્ન અથવા એક્સચેન્જ",
    },
    "menu_row_buy": {
        "en": "Help choosing or buying",
        "hi": "चुनने या खरीदने में मदद",
        "hinglish": "Choose/buy mein help",
        "gu": "પસંદગી/ખરીદીમાં મદદ",
    },
    "menu_row_team": {
        "en": "Talk to the team",
        "hi": "टीम से बात करें",
        "hinglish": "Team se baat karein",
        "gu": "ટીમ સાથે વાત કરો",
    },
    "menu_track_ask_order": {
        "en": (
            "Please share your order number (it looks like tavas1234). For your privacy, we "
            "share order details only with the WhatsApp number that placed the order."
        ),
        "hi": (
            "कृपया अपना ऑर्डर नंबर भेजें (यह tavas1234 जैसा दिखता है)। आपकी गोपनीयता के लिए, "
            "हम ऑर्डर की जानकारी केवल उसी WhatsApp नंबर पर देते हैं जिससे ऑर्डर किया गया था।"
        ),
        "hinglish": (
            "Please apna order number bhejiye (yeh tavas1234 jaisa dikhta hai). Aapki privacy "
            "ke liye, hum order ki details sirf usi WhatsApp number par dete hain jisse order "
            "kiya gaya tha."
        ),
        "gu": (
            "કૃપા કરીને તમારો ઓર્ડર નંબર મોકલો (તે tavas1234 જેવો દેખાય છે). તમારી ગોપનીયતા "
            "માટે, અમે ઓર્ડરની માહિતી ફક્ત એ જ WhatsApp નંબર પર આપીએ છીએ જેનાથી ઓર્ડર "
            "કરવામાં આવ્યો હતો."
        ),
    },
    # {store_link} is interpolated via str.format() (core/greeting_menu.buy_reply).
    "menu_buy": {
        "en": (
            "Happy to help you choose! Tell us what you are looking for, such as a style, "
            "colour or size. You can also browse the full collection here: {store_link}"
        ),
        "hi": (
            "आपकी पसंद में मदद करके हमें खुशी होगी! बताइए आप क्या ढूँढ रहे हैं, जैसे कोई "
            "स्टाइल, रंग या साइज़। आप पूरा कलेक्शन यहाँ भी देख सकते हैं: {store_link}"
        ),
        "hinglish": (
            "Aapko choose karne mein help karke khushi hogi! Bataiye aap kya dhoondh rahe "
            "hain, jaise koi style, colour ya size. Poora collection yahan bhi dekh sakte "
            "hain: {store_link}"
        ),
        "gu": (
            "તમને પસંદ કરવામાં મદદ કરીને અમને આનંદ થશે! કહો તમે શું શોધી રહ્યા છો, જેમ કે "
            "કોઈ સ્ટાઇલ, રંગ કે સાઇઝ. તમે આખું કલેક્શન અહીં પણ જોઈ શકો છો: {store_link}"
        ),
    },
    "menu_buy_no_link": {
        "en": (
            "Happy to help you choose! Tell us what you are looking for, such as a style, "
            "colour or size."
        ),
        "hi": ("आपकी पसंद में मदद करके हमें खुशी होगी! बताइए आप क्या ढूँढ रहे हैं, जैसे कोई स्टाइल, रंग या साइज़।"),
        "hinglish": (
            "Aapko choose karne mein help karke khushi hogi! Bataiye aap kya dhoondh rahe "
            "hain, jaise koi style, colour ya size."
        ),
        "gu": (
            "તમને પસંદ કરવામાં મદદ કરીને અમને આનંદ થશે! કહો તમે શું શોધી રહ્યા છો, જેમ કે કોઈ સ્ટાઇલ, રંગ કે સાઇઝ."
        ),
    },
    # --- Pre-dispatch size change (2026-12-10): fixed copy, never LLM-written. Button titles
    # are at most 20 characters (WhatsApp limit).
    "size_change_ask": {
        "en": (
            "Change {product} in order {order} from size {old} to size {new}? "
            "Your order has not shipped yet, so we can do this now."
        ),
        "hi": (
            "ऑर्डर {order} में {product} का साइज़ {old} से बदलकर {new} करें? "
            "आपका ऑर्डर अभी भेजा नहीं गया है, इसलिए हम यह अभी कर सकते हैं।"
        ),
        "hinglish": (
            "Order {order} mein {product} ka size {old} se badalkar {new} karein? "
            "Aapka order abhi ship nahi hua hai, isliye hum yeh abhi kar sakte hain."
        ),
        "gu": (
            "ઓર્ડર {order} માં {product} નો સાઇઝ {old} થી બદલીને {new} કરીએ? "
            "તમારો ઓર્ડર હજી મોકલાયો નથી, તેથી અમે આ હમણાં કરી શકીએ છીએ."
        ),
    },
    "size_change_confirm_title": {
        "en": "Confirm change",
        "hi": "बदलाव करें",
        "hinglish": "Change karein",
        "gu": "બદલો",
    },
    "size_change_keep_title": {
        "en": "Keep as it is",
        "hi": "जैसा है रहने दें",
        "hinglish": "Jaisa hai rehne do",
        "gu": "જેમ છે તેમ રાખો",
    },
    "size_change_done": {
        "en": "Done. {product} in order {order} is now size {new}. It will be dispatched as usual.",
        "hi": "हो गया। ऑर्डर {order} में {product} अब साइज़ {new} है। इसे सामान्य रूप से भेजा जाएगा।",
        "hinglish": (
            "Ho gaya. Order {order} mein {product} ab size {new} hai. "
            "Ise normal tarah se bheja jayega."
        ),
        "gu": "થઈ ગયું. ઓર્ડર {order} માં {product} હવે સાઇઝ {new} છે. તે સામાન્ય રીતે મોકલાશે.",
    },
    "size_change_kept": {
        "en": "No problem, your order stays exactly as it is.",
        "hi": "कोई बात नहीं, आपका ऑर्डर जैसा है वैसा ही रहेगा।",
        "hinglish": "Koi baat nahi, aapka order jaisa hai waisa hi rahega.",
        "gu": "કોઈ વાંધો નથી, તમારો ઓર્ડર જેમ છે તેમ જ રહેશે.",
    },
    "size_change_failed": {
        "en": (
            "We could not change the size automatically. Our team has been informed and "
            "will reply here within 48 hours."
        ),
        "hi": (
            "हम साइज़ अपने आप नहीं बदल पाए। हमारी टीम को बता दिया गया है और वह 48 घंटे के "
            "अंदर यहीं जवाब देगी।"
        ),
        "hinglish": (
            "Hum size apne aap nahi badal paye. Hamari team ko bata diya gaya hai aur woh "
            "48 ghante ke andar yahin reply karegi."
        ),
        "gu": (
            "અમે સાઇઝ આપમેળે બદલી શક્યા નથી. અમારી ટીમને જાણ કરી દેવામાં આવી છે અને તે "
            "48 કલાકમાં અહીં જ જવાબ આપશે."
        ),
    },
    "size_change_unavailable": {
        "en": (
            "Size {new} is not available for this item right now. We have passed this to our "
            "team and they will reply here within 48 hours."
        ),
        "hi": (
            "साइज़ {new} अभी इस आइटम के लिए उपलब्ध नहीं है। हमने यह हमारी टीम को दे दिया है और "
            "वह 48 घंटे के अंदर यहीं जवाब देगी।"
        ),
        "hinglish": (
            "Size {new} abhi is item ke liye available nahi hai. Humne yeh apni team ko de "
            "diya hai aur woh 48 ghante ke andar yahin reply karegi."
        ),
        "gu": (
            "સાઇઝ {new} અત્યારે આ આઇટમ માટે ઉપલબ્ધ નથી. અમે આ અમારી ટીમને આપી દીધું છે અને તે "
            "48 કલાકમાં અહીં જ જવાબ આપશે."
        ),
    },
    "size_change_not_possible": {
        "en": (
            "We cannot change this one automatically. We have passed it to our team and "
            "they will reply here within 48 hours."
        ),
        "hi": (
            "हम इसे अपने आप नहीं बदल सकते। हमने यह हमारी टीम को दे दिया है और वह 48 घंटे के अंदर यहीं जवाब देगी।"
        ),
        "hinglish": (
            "Hum ise apne aap nahi badal sakte. Humne yeh apni team ko de diya hai aur woh "
            "48 ghante ke andar yahin reply karegi."
        ),
        "gu": (
            "અમે આને આપમેળે બદલી શકતા નથી. અમે આ અમારી ટીમને આપી દીધું છે અને તે 48 કલાકમાં અહીં જ જવાબ આપશે."
        ),
    },
    "size_change_too_late": {
        "en": (
            "Your order has already been dispatched, so the size can no longer be changed "
            "here. Once it is delivered you can ask for a size exchange within 48 hours of "
            "delivery."
        ),
        "hi": (
            "आपका ऑर्डर भेजा जा चुका है, इसलिए अब यहाँ साइज़ नहीं बदला जा सकता। डिलीवरी के बाद "
            "48 घंटे के अंदर आप साइज़ एक्सचेंज माँग सकते हैं।"
        ),
        "hinglish": (
            "Aapka order dispatch ho chuka hai, isliye ab yahan size nahi badla ja sakta. "
            "Delivery ke baad 48 ghante ke andar aap size exchange maang sakte hain."
        ),
        "gu": (
            "તમારો ઓર્ડર મોકલાઈ ગયો છે, તેથી હવે અહીં સાઇઝ બદલી શકાતો નથી. ડિલિવરી પછી 48 "
            "કલાકમાં તમે સાઇઝ એક્સચેન્જ માંગી શકો છો."
        ),
    },
    "size_change_already": {
        "en": "The size on this order has already been changed once.",
        "hi": "इस ऑर्डर का साइज़ पहले ही एक बार बदला जा चुका है।",
        "hinglish": "Is order ka size pehle hi ek baar badla ja chuka hai.",
        "gu": "આ ઓર્ડરનો સાઇઝ પહેલેથી એક વાર બદલાઈ ચૂક્યો છે.",
    },
    "size_change_same": {
        "en": "That item is already size {new}, so nothing needs to change.",
        "hi": "यह आइटम पहले से ही साइज़ {new} है, इसलिए कुछ बदलने की ज़रूरत नहीं है।",
        "hinglish": "Yeh item pehle se hi size {new} hai, isliye kuch badalne ki zarurat nahi hai.",
        "gu": "આ આઇટમ પહેલેથી જ સાઇઝ {new} છે, તેથી કંઈ બદલવાની જરૂર નથી.",
    },
    "size_change_ask_which": {
        "en": (
            "Your order has more than one item:\n{items}\nWhich item number do you want to change?"
        ),
        "hi": "आपके ऑर्डर में एक से ज़्यादा आइटम हैं:\n{items}\nआप किस नंबर का आइटम बदलना चाहते हैं?",
        "hinglish": (
            "Aapke order mein ek se zyada item hain:\n{items}\n"
            "Aap kis number ka item badalna chahte hain?"
        ),
        "gu": "તમારા ઓર્ડરમાં એક કરતાં વધુ આઇટમ છે:\n{items}\nતમે કયા નંબરની આઇટમ બદલવા માંગો છો?",
    },
    # Customer exchange declined because the order already has an OPEN Shopify return (gap M1,
    # owner decision 2026-12-23): fixed copy, never LLM-written. Sent as a FIRST message, then the
    # standard case_opened 48-hour ack follows (handoff). Discloses only that a return is open.
    "exchange_blocked_open_return": {
        "en": (
            "It looks like a return is already open on this order, so we are not able to start an "
            "exchange on it here. Our team will look into it and help you shortly."
        ),
        "hi": (
            "ऐसा लगता है कि इस ऑर्डर पर पहले से एक रिटर्न चालू है, इसलिए हम यहाँ इस पर "
            "एक्सचेंज शुरू नहीं कर सकते। हमारी टीम इसे देखकर जल्द ही आपकी मदद करेगी।"
        ),
        "hinglish": (
            "Lagta hai is order par pehle se ek return chalu hai, isliye hum yahan iska exchange "
            "shuru nahi kar sakte. Hamari team ise dekhkar jaldi aapki madad karegi."
        ),
        "gu": (
            "એવું લાગે છે કે આ ઓર્ડર પર પહેલેથી એક રિટર્ન ચાલુ છે, તેથી અમે અહીં તેના પર એક્સચેન્જ શરૂ કરી શકતા નથી. "
            "અમારી ટીમ તેને જોઈને જલ્દી તમારી મદદ કરશે."
        ),
    },
    # Customer exchange declined because the open-return reverse-rule read was UNAVAILABLE
    # (throttle / transport / unreadable order) or SCOPE-DENIED (missing read_returns) -- the state
    # is UNKNOWN, so we fail closed. NEUTRAL copy: it must NOT claim a return is open (we could not
    # read one), only that the exchange cannot be processed right now and the team will help. Fixed
    # copy, no emoji. Sent as a FIRST message, then the standard case_opened 48-hour ack (handoff).
    "exchange_blocked_unavailable": {
        "en": (
            "We are not able to process an exchange on this order right now. "
            "Our team will look into it and help you shortly."
        ),
        "hi": (
            "हम अभी इस ऑर्डर पर एक्सचेंज प्रोसेस नहीं कर सकते। "
            "हमारी टीम इसे देखकर जल्द ही आपकी मदद करेगी।"
        ),
        "hinglish": (
            "Hum abhi is order par exchange process nahi kar sakte. "
            "Hamari team ise dekhkar jaldi aapki madad karegi."
        ),
        "gu": (
            "અમે અત્યારે આ ઓર્ડર પર એક્સચેન્જ પ્રોસેસ કરી શકતા નથી. "
            "અમારી ટીમ તેને જોઈને જલ્દી તમારી મદદ કરશે."
        ),
    },
    # Size-change confirm tap refused because the order now has an OPEN Shopify return (a return
    # opened between the offer and the tap). Fixed copy, no emoji; reveals only that a return is
    # already open. No mutation happens.
    "size_change_blocked_open_return": {
        "en": (
            "A return is already open on this order, so we cannot change the size here. "
            "Our team will help you with this."
        ),
        "hi": (
            "इस ऑर्डर पर पहले से एक रिटर्न चालू है, इसलिए हम यहाँ साइज़ नहीं बदल सकते। "
            "हमारी टीम इसमें आपकी मदद करेगी।"
        ),
        "hinglish": (
            "Is order par pehle se ek return chalu hai, isliye hum yahan size nahi badal sakte. "
            "Hamari team isme aapki madad karegi."
        ),
        "gu": (
            "આ ઓર્ડર પર પહેલેથી એક રિટર્ન ચાલુ છે, તેથી અમે અહીં સાઇઝ બદલી શકતા નથી. "
            "અમારી ટીમ આમાં તમારી મદદ કરશે."
        ),
    },
    # Size-change confirm tap refused because the open-return reverse-rule read was UNAVAILABLE
    # (throttle / transport / unreadable order) -- the state is UNKNOWN, so we fail closed. NEUTRAL
    # copy: it must NOT claim a return is open (we could not read it), only that the size cannot be
    # changed right now and the team will help. Fixed copy, no emoji. No mutation happens.
    "size_change_blocked_unavailable": {
        "en": (
            "We cannot change the size on this order right now. "
            "Our team will help you with this."
        ),
        "hi": (
            "हम अभी इस ऑर्डर पर साइज़ नहीं बदल सकते। "
            "हमारी टीम इसमें आपकी मदद करेगी।"
        ),
        "hinglish": (
            "Hum abhi is order par size nahi badal sakte. "
            "Hamari team isme aapki madad karegi."
        ),
        "gu": (
            "અમે અત્યારે આ ઓર્ડર પર સાઇઝ બદલી શકતા નથી. "
            "અમારી ટીમ આમાં તમારી મદદ કરશે."
        ),
    },
    # --- Address confirmation / change (Plan 3, 2026-12-20): fixed copy, never LLM-written.
    "address_confirmed": {
        "en": "Thank you! Your delivery address for order {order_name} is confirmed.",
        "hi": "धन्यवाद! ऑर्डर {order_name} का डिलीवरी पता कन्फर्म हो गया है।",
        "hinglish": "Thank you! Order {order_name} ka delivery address confirm ho gaya hai.",
        "gu": "આભાર! ઓર્ડર {order_name} નું ડિલિવરી સરનામું કન્ફર્મ થઈ ગયું છે.",
    },
    "address_readback": {
        "en": (
            "Please check the new delivery address for order {order_name}:\n\n{address}\n\n"
            "Tap the button below to update it."
        ),
        "hi": (
            "कृपया ऑर्डर {order_name} का नया डिलीवरी पता देखें:\n\n{address}\n\n"
            "इसे अपडेट करने के लिए नीचे बटन दबाएँ।"
        ),
        "hinglish": (
            "Order {order_name} ka naya delivery address check karein:\n\n{address}\n\n"
            "Update karne ke liye neeche button dabayein."
        ),
        "gu": (
            "કૃપા કરીને ઓર્ડર {order_name} નું નવું ડિલિવરી સરનામું તપાસો:\n\n{address}\n\n"
            "અપડેટ કરવા માટે નીચેનું બટન દબાવો."
        ),
    },
    "address_update_title": {
        "en": "Yes, update address",
        "hi": "हाँ, पता बदलें",
        "hinglish": "Haan, address badlo",
        "gu": "હા, સરનામું બદલો",
    },
    "address_updated": {
        "en": "Done! The delivery address for order {order_name} has been updated.",
        "hi": "हो गया! ऑर्डर {order_name} का डिलीवरी पता अपडेट कर दिया गया है।",
        "hinglish": "Ho gaya! Order {order_name} ka delivery address update kar diya gaya hai.",
        "gu": "થઈ ગયું! ઓર્ડર {order_name} નું ડિલિવરી સરનામું અપડેટ કરી દીધું છે.",
    },
    "address_same": {
        "en": (
            "That is already the delivery address on order {order_name}, "
            "so nothing needs to change."
        ),
        "hi": "यही पता पहले से ऑर्डर {order_name} पर है, इसलिए कुछ बदलने की ज़रूरत नहीं है।",
        "hinglish": (
            "Yahi address pehle se order {order_name} par hai, isliye kuch badalna nahi hai."
        ),
        "gu": "આ જ સરનામું ઓર્ડર {order_name} પર પહેલેથી છે, તેથી કંઈ બદલવાની જરૂર નથી.",
    },
    "address_too_late": {
        "en": (
            "Order {order_name} is already with the courier, so the address can no longer be "
            "changed here. Our team has been told and will help you."
        ),
        "hi": (
            "ऑर्डर {order_name} कूरियर के पास जा चुका है, इसलिए पता यहाँ अब बदला नहीं जा सकता। "
            "हमारी टीम को बता दिया गया है, वे आपकी मदद करेंगे।"
        ),
        "hinglish": (
            "Order {order_name} courier ke paas ja chuka hai, isliye address ab yahan badla nahi "
            "ja sakta. Hamari team ko bata diya gaya hai, wo aapki madad karenge."
        ),
        "gu": (
            "ઓર્ડર {order_name} કુરિયર પાસે જઈ ચૂક્યો છે, તેથી સરનામું હવે અહીં બદલી શકાતું નથી. "
            "અમારી ટીમને જાણ કરી દીધી છે, તેઓ તમને મદદ કરશે."
        ),
    },
    "address_expired": {
        "en": "That address confirmation has expired. Please send the new address again.",
        "hi": "यह पता कन्फर्मेशन समाप्त हो चुका है। कृपया नया पता फिर से भेजें।",
        "hinglish": (
            "Yeh address confirmation expire ho chuka hai. Kripya naya address phir se bhejein."
        ),
        "gu": "આ સરનામાની પુષ્ટિની મુદત પૂરી થઈ ગઈ છે. કૃપા કરીને નવું સરનામું ફરીથી મોકલો.",
    },
    "address_failed": {
        "en": (
            "Sorry, we could not update the address automatically. Our team will help you shortly."
        ),
        "hi": "क्षमा करें, हम पता अपने-आप अपडेट नहीं कर सके। हमारी टीम जल्द ही आपकी मदद करेगी।",
        "hinglish": (
            "Sorry, hum address apne-aap update nahi kar sake. "
            "Hamari team jaldi aapki madad karegi."
        ),
        "gu": "માફ કરશો, અમે સરનામું આપોઆપ અપડેટ કરી શક્યા નથી. અમારી ટીમ ટૂંક સમયમાં તમને મદદ કરશે.",
    },
    "address_send_new": {
        "en": (
            "Please send the new delivery address in one message: house number and street, "
            "city, state and pincode."
        ),
        "hi": ("कृपया नया डिलीवरी पता एक ही मैसेज में भेजें: मकान नंबर और सड़क, शहर, राज्य और पिनकोड।"),
        "hinglish": (
            "Kripya naya delivery address ek hi message mein bhejein: house number aur street, "
            "city, state aur pincode."
        ),
        "gu": ("કૃપા કરીને નવું ડિલિવરી સરનામું એક જ મેસેજમાં મોકલો: મકાન નંબર અને શેરી, શહેર, રાજ્ય અને પિનકોડ."),
    },
    "address_problem_address1": {
        "en": "Please send the full street address, with the house number and street name.",
        "hi": "कृपया पूरा पता भेजें, मकान नंबर और सड़क के नाम के साथ।",
        "hinglish": "Kripya poora address bhejein, house number aur street ke naam ke saath.",
        "gu": "કૃપા કરીને પૂરું સરનામું મોકલો, મકાન નંબર અને શેરીના નામ સાથે.",
    },
    "address_problem_city": {
        "en": "Please tell us the city for the delivery address.",
        "hi": "कृपया डिलीवरी पते का शहर बताएँ।",
        "hinglish": "Kripya delivery address ka city batayein.",
        "gu": "કૃપા કરીને ડિલિવરી સરનામાનું શહેર જણાવો.",
    },
    "address_problem_state": {
        "en": "Please tell us the state for the delivery address (for example, Gujarat).",
        "hi": "कृपया डिलीवरी पते का राज्य बताएँ (जैसे Gujarat)।",
        "hinglish": "Kripya delivery address ka state batayein (jaise Gujarat).",
        "gu": "કૃપા કરીને ડિલિવરી સરનામાનું રાજ્ય જણાવો (જેમ કે Gujarat).",
    },
    "address_problem_pincode": {
        "en": "The pincode looks incomplete. Please send a valid 6-digit pincode.",
        "hi": "पिनकोड अधूरा लग रहा है। कृपया 6 अंकों का सही पिनकोड भेजें।",
        "hinglish": "Pincode adhura lag raha hai. Kripya 6 digit ka sahi pincode bhejein.",
        "gu": "પિનકોડ અધૂરો લાગે છે. કૃપા કરીને 6 અંકનો સાચો પિનકોડ મોકલો.",
    },
    "address_problem_phone": {
        "en": "Please send a valid 10-digit mobile number for the delivery.",
        "hi": "कृपया डिलीवरी के लिए 10 अंकों का सही मोबाइल नंबर भेजें।",
        "hinglish": "Kripya delivery ke liye 10 digit ka sahi mobile number bhejein.",
        "gu": "કૃપા કરીને ડિલિવરી માટે 10 અંકનો સાચો મોબાઇલ નંબર મોકલો.",
    },
    # --- Pincode verification (Plan 4, 2026-12-21): fixed copy, never LLM-written.
    "pincode_tap_prompt": {
        "en": (
            "Pincode {pincode} belongs to {place}, {state}, but your address says {city}. "
            "Please send the correct full address, or tap the button below if your address "
            "is correct."
        ),
        "hi": (
            "पिनकोड {pincode} {place}, {state} का है, लेकिन आपके पते में {city} लिखा है। "
            "कृपया सही पूरा पता भेजें, या अगर आपका पता सही है तो नीचे बटन दबाएँ।"
        ),
        "hinglish": (
            "Pincode {pincode} {place}, {state} ka hai, lekin aapke address mein {city} likha hai. "
            "Kripya sahi poora address bhejein, ya agar aapka address sahi hai to neeche "
            "button dabayein."
        ),
        "gu": (
            "પિનકોડ {pincode} {place}, {state} નો છે, પરંતુ તમારા સરનામામાં {city} લખેલું છે. "
            "કૃપા કરીને સાચું પૂરું સરનામું મોકલો, અથવા તમારું સરનામું સાચું હોય તો નીચેનું "
            "બટન દબાવો."
        ),
    },
    "pincode_tap_prompt_invalid": {
        "en": (
            "Pincode {pincode} does not look valid. Please send the correct full address, "
            "or tap the button below if your address is correct."
        ),
        "hi": (
            "पिनकोड {pincode} सही नहीं लग रहा है। कृपया सही पूरा पता भेजें, "
            "या अगर आपका पता सही है तो नीचे बटन दबाएँ।"
        ),
        "hinglish": (
            "Pincode {pincode} sahi nahi lag raha hai. Kripya sahi poora address bhejein, "
            "ya agar aapka address sahi hai to neeche button dabayein."
        ),
        "gu": (
            "પિનકોડ {pincode} સાચો લાગતો નથી. કૃપા કરીને સાચું પૂરું સરનામું મોકલો, "
            "અથવા તમારું સરનામું સાચું હોય તો નીચેનું બટન દબાવો."
        ),
    },
    # Used when the zip, city or expected place/state is missing, so no "None" is ever printed.
    "pincode_tap_prompt_generic": {
        "en": (
            "We could not verify the pincode in your address. Please send the correct full "
            "address, or tap the button below if your address is correct."
        ),
        "hi": (
            "हम आपके पते का पिनकोड जाँच नहीं पाए। कृपया सही पूरा पता भेजें, "
            "या अगर आपका पता सही है तो नीचे बटन दबाएँ।"
        ),
        "hinglish": (
            "Hum aapke address ka pincode check nahi kar paaye. Kripya sahi poora address "
            "bhejein, ya agar aapka address sahi hai to neeche button dabayein."
        ),
        "gu": (
            "અમે તમારા સરનામાનો પિનકોડ ચકાસી શક્યા નથી. કૃપા કરીને સાચું પૂરું સરનામું મોકલો, "
            "અથવા તમારું સરનામું સાચું હોય તો નીચેનું બટન દબાવો."
        ),
    },
    "pincode_review_title": {
        "en": "Address is correct",
        "hi": "पता सही है",
        "hinglish": "Address sahi hai",
        "gu": "સરનામું સાચું છે",
    },
    "pincode_review_done": {
        "en": (
            "Thank you. We have noted that the address for order {order_name} is correct, "
            "and our team will check it."
        ),
        "hi": (
            "धन्यवाद। हमने नोट कर लिया है कि ऑर्डर {order_name} का पता सही है, और हमारी टीम इसे जाँच लेगी।"
        ),
        "hinglish": (
            "Thank you. Humne note kar liya hai ki order {order_name} ka address sahi hai, "
            "aur hamari team ise check karegi."
        ),
        "gu": ("આભાર. અમે નોંધ્યું છે કે ઓર્ડર {order_name} નું સરનામું સાચું છે, અને અમારી ટીમ તેને તપાસશે."),
    },
}


def copy_for(key: str, language: str) -> str:
    """Return the fixed reply string for a key/language, falling back to English.

    Raises KeyError on an unknown key -- call sites are internal, never user input.
    """
    entry = _COPY[key]
    return entry.get(language, entry[DEFAULT_LANGUAGE])
