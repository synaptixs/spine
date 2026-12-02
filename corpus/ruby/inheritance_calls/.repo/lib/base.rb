class Base
  def save
    persist
  end

  def persist
    true
  end

  def self.table
    "items"
  end
end
