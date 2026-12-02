class Post < ApplicationRecord
  belongs_to :account
  belongs_to :repost, class_name: "Post", optional: true
  belongs_to :client, class_name: "OAuth::Client", optional: true
end
