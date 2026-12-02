class Item < Base
  include Auditable
  prepend Tracing
  extend Finders

  def save
    audit
    super
  end

  def touch
    save
    persist
  end

  def self.everything
    find_all
    table
  end
end
