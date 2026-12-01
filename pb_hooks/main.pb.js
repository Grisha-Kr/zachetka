/// <reference path="../pb_data/types.d.ts" />

onRecordCreateRequest((e) => {
  require(`${__hooks}/records_lib.js`).register(e);
}, "users");

onRecordCreateRequest((e) => {
  require(`${__hooks}/records_lib.js`).saveAttachment(e);
}, "attachments");

onRecordUpdateRequest((e) => {
  require(`${__hooks}/records_lib.js`).saveAttachment(e);
}, "attachments");

onFileDownloadRequest((e) => {
  e.requestEvent.response.header().set("Cache-Control", "private, no-store");
  e.next();
}, "users");

// Настройки из окружения:
// APP_URL — адрес приложения для писем (сброс пароля);
// BEHIND_PROXY=1 — приложение стоит за Caddy, настоящий IP посетителя берётся из X-Forwarded-For.
onBootstrap((e) => {
  e.next();
  const s = $app.settings();
  let changed = false;
  const url = $os.getenv("APP_URL");
  if (url && s.meta.appURL !== url) {
    s.meta.appURL = url;
    changed = true;
  }
  if ($os.getenv("BEHIND_PROXY") === "1") {
    const h = s.trustedProxy.headers || [];
    if (h.length !== 1 || h[0] !== "X-Forwarded-For") {
      s.trustedProxy.headers = ["X-Forwarded-For"];
      changed = true;
    }
  }
  if (changed) $app.save(s);
});

// Сведения для экрана входа и политики конфиденциальности.
routerAdd("GET", "/api/zachetka/setup", (e) => {
  return e.json(200, {
    firstRun: require(`${__hooks}/records_lib.js`).firstRun(e.app),
    owner: $os.getenv("OWNER_NAME") || "",
    contact: $os.getenv("CONTACT_EMAIL") || "",
  });
});
