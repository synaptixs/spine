require_relative "../lib/cart"

RSpec.describe Cart do
  let(:cart) { Cart.new }

  it "totals" do
    expect(Cart.empty.total).to eq(0)
    build_cart
  end

  def build_cart
    Ledger.clear
  end
end
