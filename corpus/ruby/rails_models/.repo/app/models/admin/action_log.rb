module Admin
  class ActionLog < ApplicationRecord
    belongs_to :account
    belongs_to :target, class_name: "Report"
  end
end
