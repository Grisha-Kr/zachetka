// Проверки и сохранение выполняются на одном соединении для записи PocketBase.
function transaction(e, callback) {
  const app = e.app;
  app.runInTransaction((tx) => {
    e.app = tx;
    try {
      callback(tx);
    } finally {
      e.app = app;
    }
  });
}

function register(e) {
  const body = e.requestInfo().body || {};
  transaction(e, (app) => {
    const first = app.countRecords("users") === 0;
    if (e.hasSuperuserAuth()) {
      if (first) completeSetup(app);
      e.next();
      return;
    }

    e.record.set("suspended", false);
    if (first) {
      const expected = $os.getenv("SETUP_CODE") || "";
      const supplied = String(body.setup_code || "").trim();
      if (!expected || !$security.equal($security.sha256(supplied), $security.sha256(expected))) {
        throw new BadRequestError("Для создания аккаунта владельца нужен код установки с сервера.");
      }
      if (setupCompleted(app)) throw new BadRequestError("Первичная настройка уже завершена.");
      e.record.set("role", "admin");
      e.record.set("access_until", "");
      completeSetup(app);
      e.next();
      return;
    }

    const code = String(body.invite || "").trim().toUpperCase();
    if (!code) throw new BadRequestError("Для регистрации нужен код приглашения.");
    const invites = app.findRecordsByFilter("invites", "code = {:code}", "", 1, 0, { code });
    const invite = invites[0];
    if (!invite) throw new BadRequestError("Такого кода приглашения нет. Проверьте, что он введён без ошибок.");
    const max = invite.getInt("max_uses");
    if (max > 0 && invite.getInt("uses") >= max) {
      throw new BadRequestError("Это приглашение уже использовано.");
    }
    const expires = invite.getString("expires");
    if (expires && expires < new Date().toISOString().slice(0, 10)) {
      throw new BadRequestError("Срок действия приглашения истёк.");
    }
    e.record.set("role", "user");
    e.record.set("access_until", require(`${__hooks}/access_lib.js`).untilFor(invite.getString("access_period")));
    invite.set("uses", invite.getInt("uses") + 1);
    app.save(invite);
    e.next();
  });
}

function setupCompleted(app) {
  const setup = new DynamicModel({ completed: 0 });
  app.db().newQuery("SELECT completed FROM zachetka_setup WHERE id = 1").one(setup);
  return !!setup.completed;
}

function firstRun(app) {
  return app.countRecords("users") === 0 && !setupCompleted(app);
}

function completeSetup(app) {
  app.db().newQuery("UPDATE zachetka_setup SET completed = 1 WHERE id = 1").execute();
}

function saveAttachment(e) {
  transaction(e, (app) => {
    const record = e.record;
    const owner = record.getString("owner");
    const isNew = record.isNew();
    const current = isNew ? null : app.findRecordById("attachments", record.id);
    // Запись загружена HTTP-обработчиком до начала транзакции.
    // При одновременной замене просим повторить запрос с актуальным файлом.
    if (current && current.getString("file") !== record.original().getString("file")) {
      throw new ApiError(409, "Файл уже изменился. Обновите страницу и повторите действие.");
    }
    const oldSize = current ? current.getInt("size") : 0;
    const files = record.getUnsavedFiles("file");
    const size = files.length ? files[0].size : oldSize;
    record.set("size", size);

    // Правка подписи или уменьшение файла разрешены и при превышенном лимите.
    if (size > oldSize && !e.hasSuperuserAuth()) {
      const quotaMb = parseInt($os.getenv("USER_QUOTA_MB"), 10) || 500;
      const row = new DynamicModel({ total: 0 });
      app.db().select("COALESCE(SUM(size), 0) as total")
        .from("attachments").where($dbx.hashExp({ owner })).one(row);
      if (row.total - oldSize + size > quotaMb * 1024 * 1024) {
        throw new BadRequestError(`Место для файлов закончилось: на одного пользователя ${quotaMb} МБ. Удалите ненужные файлы.`);
      }
    }
    e.next();
  });
}

module.exports = { firstRun, register, saveAttachment };
