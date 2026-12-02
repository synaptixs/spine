class Notification < ApplicationRecord
  belongs_to :activity, polymorphic: true
end
