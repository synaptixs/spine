class Ledger
  def self.post(entry)
    Billing::Invoice.issue(1)
    Admin::Report.new.render
  end
end
