class Record < ActiveRecord::Base
  def archive
    update_column(:archived, true)
    mark
  end

  def mark
    true
  end
end
