ActiveRecord::Schema[8.1].define(version: 1) do
  create_table "posts", force: :cascade do |t|
    t.string "title"
  end

  create_view "post_stats", sql_definition: <<-SQL
      SELECT 1
  SQL
end
