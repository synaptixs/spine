module Auditable
  def audit
    log_change
  end

  def log_change
    true
  end
end
