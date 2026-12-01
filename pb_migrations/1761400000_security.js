/// <reference path="../pb_data/types.d.ts" />

migrate((app) => {
  const users = app.findCollectionByNameOrId("users");
  users.fields.getByName("avatar").protected = true;
  // Администратор приложения видит фото в списке пользователей.
  // Обычные запросы записей users по-прежнему проверяют владельца.
  users.viewRule = 'id = @request.auth.id || (@request.context = "protectedFile" && @request.auth.role = "admin")';
  app.save(users);

  app.db().newQuery("CREATE TABLE zachetka_setup (id INTEGER PRIMARY KEY, completed INTEGER NOT NULL)").execute();
  app.db().newQuery("INSERT INTO zachetka_setup VALUES (1, EXISTS(SELECT 1 FROM users))").execute();

  // Исправляем ранее заниженные или завышенные размеры после замены файла.
  const fs = app.newFilesystem();
  try {
    let lastId = "";
    while (true) {
      const records = app.findRecordsByFilter("attachments", "id > {:id}", "id", 200, 0, { id: lastId });
      if (!records.length) break;
      for (const record of records) {
        lastId = record.id;
        const key = record.baseFilesPath() + "/" + record.getString("file");
        const size = fs.exists(key) ? fs.attributes(key).size : 0;
        if (size !== record.getInt("size")) {
          app.db().newQuery("UPDATE attachments SET size = {:size} WHERE id = {:id}")
            .bind({ size, id: record.id }).execute();
        }
      }
    }
  } finally {
    fs.close();
  }
}, (app) => {
  const users = app.findCollectionByNameOrId("users");
  users.fields.getByName("avatar").protected = false;
  users.viewRule = "id = @request.auth.id";
  app.save(users);
  app.db().newQuery("DROP TABLE zachetka_setup").execute();
  // Исправленные размеры файлов остаются точными после возврата схемы.
});
