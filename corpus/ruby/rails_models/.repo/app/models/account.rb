class Account < ApplicationRecord
  has_many :statuses, inverse_of: :account
  has_one :user
  has_many :notifications, as: :activity
  belongs_to :moved_to_account, class_name: "Account", optional: true
  has_and_belongs_to_many :tags
end
