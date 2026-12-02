ActiveRecord::Schema[8.1].define(version: 2026_12_02_000000) do
  create_table "accounts", force: :cascade do |t|
    t.string "username", null: false
    t.bigint "moved_to_account_id"
    t.timestamps
  end

  create_table "statuses", force: :cascade do |t|
    t.text "text"
    t.bigint "account_id", null: false
    t.bigint "reblog_of_id"
    t.index ["account_id"], name: "index_statuses_on_account_id"
  end

  create_table "people", force: :cascade do |t|
    t.bigint "account_id"
  end

  add_foreign_key "statuses", "accounts"
  add_foreign_key "statuses", "statuses", column: "reblog_of_id"
  add_foreign_key "people", "accounts", on_delete: :cascade
end
