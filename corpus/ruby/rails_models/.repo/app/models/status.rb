class Status < ApplicationRecord
  belongs_to :account
  belongs_to :reblog, class_name: "Status", optional: true
  belongs_to :application, class_name: "Doorkeeper::Application", optional: true
end
