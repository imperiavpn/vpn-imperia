# Telegram: правила оплаты цифровых услуг — памятка для sihavpn

> Проверять перед ЛЮБЫМ изменением платёжного флоу (бот / Mini App / ЛК).
> Основано на ПЕРВОИСТОЧНИКЕ Telegram (прочитан ноя-2026): Bot Developer ToS §6
> + Bot Payments API. ⚠️ Я не юрист — при сомнениях сверяйся с ToS и поддержкой.

## Правило Telegram — дословно (ToS §6)

**§6.1 Physical Goods and Services:** можно сторонние платёжные провайдеры
(карта/СБП/Platega) на своё усмотрение.

**§6.2 Digital Goods and Services (КЛЮЧЕВОЕ):**
> «transactions for digital goods and services **cannot be processed through
> third-party payment providers**. Accordingly, **all transactions pertaining to
> digital goods and services must be executed exclusively through the exchange of
> Telegram Stars**…»
> «If your TPA is found to be **using alternative payment systems for digital goods
> and services**… we may have to make your TPA **inaccessible from store versions of
> Telegram** [iOS/Android] or terminate it from Bot Platform.»

- **TPA** = твой бот и его Mini App.
- Определение «digital goods and services» = по правилам **Apple/Google** (то, что
  обязано продаваться через in-app purchase): подписки, доступ к ПО/сервису,
  внутренняя валюта/кредиты/баланс для цифровой услуги — ВСЁ это «цифра».
- **Bot Payments API** прямо: стандартные платёжки — только physical; для digital —
  Stars; «not allowed to accept payments for digital goods… from **iOS users**».

## Честный вердикт по sihavpn

**ВПН — это цифровая услуга** (подписка на доступ к сервису). Пополнение баланса,
из которого оплачивается ВПН, Apple/Google трактуют как IAP-«цифру» (форма «кошелька»
сути не меняет — деньги идут за цифровую услугу).

Наш флоу: бот/Mini App → **внешняя Platega** (сторонний провайдер) → ВПН из баланса.
По **дословному** тексту §6.2 это = «using alternative payment systems for digital
goods and services» → **НЕ соответствует** правилу (для цифры разрешены только Stars).
Внешняя страница / «это всего лишь пополнение баланса» **НЕ дают явного исключения**:
в ToS нет оговорки «внешний сайт — можно», а формулировка широкая («all transactions
pertaining to digital goods and services»).

⚠️ Моя прежняя оценка «низкий риск / разрешено» была по сторонним блогам и
**неверна** относительно первоисточника.

## Реальная экспозиция (что именно грозит)

- Санкция по §6.2 — **notice (уведомление владельцу), затем** «сделать бота/Mini App
  **недоступным из STORE-версий Telegram**» (iOS App Store / Google Play) **или**
  терминировать с Bot Platform. Корень — IAP-политика Apple/Google.
- Значит острее всего риск для **мобильных** юзеров (заходящих в бота/Mini App из
  iOS/Android Telegram). **Desktop/Web** Telegram под App-Store-правила не подпадают —
  там «store versions» санкция не бьёт так же.
- Это **notice-then-enforce** (не мгновенный бан) → есть окно отреагировать.
- Правоприменение дискреционное/по жалобам, но ТЕКСТ покрывает наш случай прямо.

## Варианты (решение бизнес-уровня — за владельцем)

1. **Добавить Telegram Stars** как способ оплаты для покупки/пополнения ВНУТРИ
   Telegram (`sendInvoice` с `currency="XTR"` + обработчики `pre_checkout`/
   `successful_payment`/`/paysupport`/refund). Единственный путь, прямо разрешающий
   продавать цифру через бот/Mini App. Может идти ПАРАЛЛЕЛЬНО внешней карте
   (для сайта/десктопа). Минусы: Telegram/Apple/Google берут комиссию со Stars;
   вывод Stars→фиат (Fragment/TON) — отдельная механика; пересчёт экономики.
2. **Вынести продажу полностью ИЗ Telegram:** бот/Mini App НЕ предлагают покупку/
   пополнение внутри Telegram вообще; юзер покупает на **самостоятельном сайте**
   (не как Mini App, без «купить тут» в боте), бот только выдаёт конфиги по факту
   баланса. Снижает (не обнуляет) риск — строгое чтение всё равно вяжет TPA, если
   он ведёт продажу; и хуже UX.
3. **Принять риск / статус-кво:** оставить внешнюю Platega, понимая, что экспозиция —
   «скрытие от iOS/Android-юзеров после notice». Мониторить уведомления, быть готовым
   переключиться на Stars.

## Чек-лист самопроверки (при каждой правке оплаты)

- [ ] Что продаём через бот/Mini App — это **digital** (подписка/доступ/баланс под
      цифру) или **physical**? ВПН = digital → правило Stars применимо.
- [ ] Для digital внутри Telegram оплата идёт **только Stars** (`sendInvoice` XTR)?
      Если платёж уходит на стороннюю платёжку (карта/СБП/Platega) — это и есть
      запрещённое §6.2.
- [ ] Нативных карт-инвойсов для digital нет (стандартный `sendInvoice` с
      provider_token разрешён ТОЛЬКО для physical).
- [ ] `/paysupport` реализован (требование §6.2.1), если принимаем Stars.

## Первоисточники

- **Bot Payments API:** https://core.telegram.org/bots/payments
- **Bot Payments (digital, Stars):** https://core.telegram.org/bots/payments-stars
- **Bot Developer ToS:** https://telegram.org/tos/bot-developers  (раздел **§6**)
- Apple IAP guidelines / Google Play payments policy (определение «digital goods»).
