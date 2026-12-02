module Billing
  class Invoice
    def self.issue(amount)
      new
    end

    def self.void_all
      true
    end

    def total
      Tax.rate
      Billing::Tax.rate
      Invoice.void_all
      Ledger.post(self)
      JSON.generate({})
      Invoice.where(open: true)
      MAX_LINES.times { |i| i }
    end
  end

  class Tax
    def self.rate
      0.2
    end
  end

  MAX_LINES = 10
end
