class User < ApplicationRecord
  self.table_name = "people"
  belongs_to :account
end
