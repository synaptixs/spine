class Post < ApplicationRecord
  include Commentable
  has_many :taggings
  has_many :tags, through: :taggings
  belongs_to :author, polymorphic: true
  belongs_to :category
  belongs_to :owner, class_name: OWNER_CLASS
end
